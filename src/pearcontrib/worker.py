"""Resource-aware OpenCode worker dispatch, resume, budget, and control."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import attempts, bootstrap, leases, operation_recovery, queue, worktrees
from .db import Store
from .errors import BudgetExceeded, LeaseError, NotFoundError, ValidationError
from .handoff import build_handoff
from .ids import canonical_json, new_id, sha256_text
from .lifecycle import observation_freshness
from .opencode import DEFAULT_AGENT, DEFAULT_MODEL, OpenCodeAdapter
from .plans import current_plan
from .repositories import get_repository
from .tasks import get_task, update_task
from .util import require_text

WORKER_LOG_DIR = "worker-logs"


def _metadata(row) -> dict:
    try:
        return json.loads(row["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


def _merge_task_metadata(store: Store, task_id: str, values: dict, *, actor: str) -> None:
    task = get_task(store, task_id)
    metadata = _metadata(task)
    metadata.update(values)
    update_task(store, task_id, metadata=metadata, actor=actor)


def _update_attempt_metadata(store: Store, attempt_id: str, values: dict) -> None:
    row = store.one("SELECT * FROM execution_attempts WHERE id = ?", (attempt_id,))
    if row is None:
        raise NotFoundError(f"attempt not found: {attempt_id}")
    metadata = _metadata(row)
    metadata.update(values)
    with store.tx(immediate=True):
        store.execute(
            "UPDATE execution_attempts SET metadata_json = ? WHERE id = ?",
            (canonical_json(metadata), attempt_id),
        )


def _containment_unconfirmed(store: Store, task_id: str) -> bool:
    """Whether a spawned worker's process tree has not been confirmed stopped."""
    task = store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if task is not None and _metadata(task).get("worker_reconciliation_required"):
        return True
    attempt = store.one(
        "SELECT * FROM execution_attempts WHERE task_id = ? "
        "ORDER BY number DESC LIMIT 1",
        (task_id,),
    )
    if attempt is None:
        return False
    metadata = _metadata(attempt)
    if metadata.get("worker_containment_unconfirmed"):
        return True
    receipt = metadata.get("worker_receipt")
    return isinstance(receipt, dict) and receipt.get("descendants_stopped") is False


def record_worker_session(
    store: Store,
    *,
    session_id: str,
    task_id: str,
    attempt_id: str,
    workspace_path: str,
    model: str,
) -> None:
    session_id = require_text(session_id, "session_id")
    workspace_path = str(Path(workspace_path).expanduser().resolve())
    existing = store.one("SELECT * FROM worker_sessions WHERE session_id = ?", (session_id,))
    if existing is not None:
        if (
            existing["task_id"] != task_id
            or str(existing["workspace_path"]) != workspace_path
        ):
            raise ValidationError(
                "saved OpenCode session is bound to another task or workspace"
            )
        with store.tx(immediate=True):
            store.execute(
                "UPDATE worker_sessions SET attempt_id = ?, last_used_at = ? WHERE session_id = ?",
                (attempt_id, store.now_text(), session_id),
            )
        return
    now = store.now_text()
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO worker_sessions(session_id, task_id, attempt_id,
                                        workspace_path, model, created_at,
                                        last_used_at, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, '{}')
            """,
            (session_id, task_id, attempt_id, workspace_path, model, now, now),
        )


def latest_worker_session(store: Store, task_id: str):
    return store.one(
        "SELECT * FROM worker_sessions WHERE task_id = ? "
        "ORDER BY last_used_at DESC, created_at DESC LIMIT 1",
        (task_id,),
    )


def assert_session_workspace(
    store: Store, session_id: str, *, task_id: str, workspace_path: str
) -> None:
    row = store.one("SELECT * FROM worker_sessions WHERE session_id = ?", (session_id,))
    if row is None:
        raise NotFoundError(f"OpenCode session is not recorded: {session_id}")
    if row["task_id"] != task_id:
        raise ValidationError("OpenCode session belongs to another task")
    if str(row["workspace_path"]) != str(Path(workspace_path).expanduser().resolve()):
        raise ValidationError("OpenCode session is bound to another workspace")


def _process_identity(pid: int) -> str | None:
    stat = Path(f"/proc/{pid}/stat")
    if stat.is_file():
        try:
            fields = stat.read_text(encoding="utf-8").split()
            return f"proc:{fields[21]}"
        except (OSError, IndexError):
            return None
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return f"ps:{value}" if result.returncode == 0 and value else None


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _reclassify_running_operations(store: Store, task_id: str) -> None:
    for operation in store.all(
        "SELECT id FROM operations WHERE task_id = ? AND state = 'running'", (task_id,)
    ):
        try:
            operation_recovery.mark_operation_unknown(
                store,
                str(operation["id"]),
                "worker was stopped; pending remote effect outcome is unknown",
                actor="worker-control",
            )
        except Exception:
            pass


def terminate_active_attempt(
    store: Store,
    task_id: str,
    *,
    reason: str,
    confirmed_process_identity: bool = False,
) -> dict:
    """Stop a recorded worker group only when its process identity is confirmed."""
    attempt = store.one(
        "SELECT * FROM execution_attempts WHERE task_id = ? AND status = 'running' "
        "ORDER BY number DESC LIMIT 1",
        (task_id,),
    )
    if attempt is None:
        _reclassify_running_operations(store, task_id)
        return {"terminated": False, "reason": "no running attempt"}
    metadata = _metadata(attempt)
    pid = metadata.get("worker_pid")
    pgid = metadata.get("worker_pgid")
    identity = metadata.get("worker_process_identity")
    if not isinstance(pid, int) or not isinstance(pgid, int):
        raise ValidationError("running attempt has no recorded process identity")
    current = _process_identity(pid)
    if not confirmed_process_identity and (not identity or current != identity):
        raise ValidationError(
            "worker process identity cannot be confirmed; refusing to signal a possibly reused PID"
        )
    if pgid != pid:
        raise ValidationError("worker process group does not match its recorded identity")
    if _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 2.0
        while _group_alive(pgid) and time.monotonic() < deadline:
            time.sleep(0.02)
        if _group_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.monotonic() + 2.0
            while _group_alive(pgid) and time.monotonic() < deadline:
                time.sleep(0.02)
    if _group_alive(pgid):
        raise ValidationError("worker process group could not be confirmed stopped")
    attempts.finish_attempt(
        store,
        str(attempt["id"]),
        status="interrupted",
        notes=reason,
        actor="worker-control",
    )
    _reclassify_running_operations(store, task_id)
    leases.release_task_work_leases(store, task_id, actor="worker-control")
    return {"terminated": True, "attempt_id": str(attempt["id"]), "reason": reason}


def _start_heartbeat(core, lease_objects, stop_event: threading.Event):
    refs = [lease.ref for lease in lease_objects]

    def _beat() -> None:
        from .db import Store

        connection = Store.for_paths(core.paths, clock=core.clock)
        try:
            while not stop_event.wait(30.0):
                for ref in refs:
                    try:
                        leases.heartbeat(connection, ref, 3600)
                    except Exception:
                        pass
        finally:
            connection.close()

    thread = threading.Thread(target=_beat, daemon=True)
    thread.start()
    return thread


def _budget_precheck(store: Store, task_id: str, timeout: float) -> None:
    task = get_task(store, task_id)
    metadata = _metadata(task)
    budget_seconds = metadata.get("worker_budget_seconds")
    spent_seconds = float(metadata.get("worker_time_spent_seconds") or 0.0)
    if budget_seconds is not None:
        if float(budget_seconds) <= spent_seconds:
            raise BudgetExceeded("worker time budget is exhausted")
        if timeout > float(budget_seconds) - spent_seconds:
            raise BudgetExceeded(
                "requested worker timeout exceeds the remaining durable time budget"
            )
    if int(task["attempts_used"]) >= int(task["max_attempts"]):
        raise BudgetExceeded("task attempt budget is exhausted")


def _ensure_implementation_freshness(store: Store, task_id: str) -> None:
    freshness = observation_freshness(store, task_id)
    if not freshness["fresh"]:
        raise ValidationError(
            "dedup/policy observations are missing, stale, or incomplete; "
            "refresh investigation before implementation dispatch"
        )


def _intent_metadata(context: dict) -> dict:
    return {
        "worker_model": context["model"],
        "worker_agent": context["agent"],
        "worker_mode": context["mode"],
        "worker_workspace": context["workspace"],
        "worker_execution_boundary": context["boundary"],
        "worker_resume_session_id": context.get("session_id"),
        "worker_prompt_hash": context["prompt_hash"],
        "worker_tokens_unknown": True,
        "worker_cost_unknown": True,
    }


def dispatch_task(
    core,
    runner,
    *,
    task_id: str,
    identity: str,
    owner: str,
    workspace_path: str | None = None,
    mode: str = "implement",
    model: str = DEFAULT_MODEL,
    agent: str = DEFAULT_AGENT,
    timeout: float = 1800.0,
    plan_id: str | None = None,
    trusted_host: bool = False,
    isolation_argv: list[str] | None = None,
    resume_session_id: str | None = None,
    leases_in: list | None = None,
    cancel_event=None,
    opencode_executable: str = "opencode",
    extra_env: dict[str, str] | None = None,
    actor: str = "worker",
) -> dict:
    if mode not in ("investigate", "implement"):
        raise ValidationError(f"invalid worker mode: {mode}")
    if not model.strip():
        raise ValidationError("worker model must be non-empty")
    store: Store = core.store
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    plan = current_plan(store, task_id) if plan_id is None else store.one(
        "SELECT * FROM plans WHERE id = ?", (plan_id,)
    )
    if mode == "implement" and (plan is None or plan["status"] != "accepted"):
        raise ValidationError("implementation dispatch requires the accepted plan")
    if plan is not None and plan["status"] != "accepted":
        raise ValidationError("worker plan must be currently accepted")
    plan_id_value = str(plan["id"]) if plan is not None else None
    if mode == "implement" and str(task["stage"]) != "implementing":
        raise ValidationError("implementation dispatch requires stage 'implementing'")
    if mode == "implement":
        _ensure_implementation_freshness(store, task_id)
    if workspace_path is None:
        registration = worktrees.latest_worktree(store, task_id, owner)
        if registration is None:
            raise ValidationError("no registered workspace for this task and owner")
        workspace_path = str(registration["path"])
    workspace = str(Path(workspace_path).expanduser().resolve())
    worktrees.assert_worktree_owned(
        store,
        task_id=task_id,
        repository_id=str(repository["id"]),
        path=workspace,
        owner=owner,
    )
    if bootstrap.get_destination(store, task_id) is not None:
        bootstrap.attest_destination(store, runner, task_id=task_id, workspace_path=workspace)
    state = worktrees.capture_owned_workspace(
        store,
        runner,
        task_id=task_id,
        repository_id=str(repository["id"]),
        path=workspace,
        owner=owner,
    )
    if state.truncated or not state.content_complete:
        raise ValidationError("workspace cannot be captured completely")
    if resume_session_id:
        assert_session_workspace(
            store, resume_session_id, task_id=task_id, workspace_path=workspace
        )
    elif latest_worker_session(store, task_id) is not None:
        latest = latest_worker_session(store, task_id)
        resume_session_id = str(latest["session_id"])
        assert_session_workspace(
            store, resume_session_id, task_id=task_id, workspace_path=workspace
        )
    _budget_precheck(store, task_id, timeout)
    if isolation_argv is not None:
        isolation_argv = [str(part) for part in isolation_argv]
        if not isolation_argv or any(not part for part in isolation_argv):
            raise ValidationError("isolation argv must contain non-empty arguments")
        boundary = "external_isolated"
    else:
        if not trusted_host:
            raise ValidationError(
                "host execution requires explicit trusted-host acknowledgement; "
                "configure an isolated runner argv or pass --trusted-host"
            )
        boundary = "trusted_host"
    core.authorizer.require(
        identity=identity,
        action="local_execute",
        repository_id=str(repository["id"]),
        task_id=task_id,
        plan_id=plan_id_value,
        subject_fingerprint=state.fingerprint,
        target={"target": workspace},
    )
    lease_owner = f"{owner}:{new_id('worker')}"
    lease_objects = leases_in or leases.acquire_work_leases(
        store, task_id, lease_owner, 3600
    )
    task_lease = next(
        lease.ref for lease in lease_objects if lease.resource == f"task:{task_id}"
    )
    attempt_id = None
    result = None
    containment_ok = True
    started = time.monotonic()
    heartbeat_stop = threading.Event()
    heartbeat = _start_heartbeat(core, lease_objects, heartbeat_stop)
    try:
        attempt_id = attempts.start_attempt(
            store,
            task_id,
            task_lease,
            plan_id=plan_id_value,
            subject_fingerprint=state.fingerprint,
            notes=f"OpenCode {mode} dispatch",
            actor=identity,
        )
        worker_actions = ["read", "glob", "grep"]
        if mode == "implement":
            worker_actions.extend(["edit", "shell"])
        handoff = build_handoff(
            store,
            task_id,
            workspace_path=workspace,
            fingerprint=state.fingerprint,
            mode=mode,
            worker_actions=worker_actions,
        )
        context = {
            "model": model,
            "agent": agent,
            "mode": mode,
            "workspace": workspace,
            "boundary": boundary,
            "session_id": resume_session_id,
            "prompt_hash": sha256_text(handoff.text),
        }
        _update_attempt_metadata(store, attempt_id, {"worker_intent": context})
        log_path = core.paths.root / WORKER_LOG_DIR / f"{attempt_id}.jsonl"

        def _on_start(process) -> None:
            nonlocal containment_ok
            # Once a process exists, containment is unknown until the adapter
            # confirms the whole group stopped. An exception between spawn and
            # that confirmation must not release the worker's slots.
            containment_ok = False
            _update_attempt_metadata(
                store,
                attempt_id,
                {
                    "worker_pid": process.pid,
                    "worker_pgid": process.pid,
                    "worker_process_identity": _process_identity(process.pid),
                    "worker_containment_unconfirmed": True,
                },
            )

        adapter = OpenCodeAdapter(
            runner,
            executable=opencode_executable,
            model=model,
            agent=agent,
            artifacts=core.artifacts,
        )
        result = adapter.run(
            workspace=workspace,
            message=handoff.text,
            mode=mode,
            session_id=resume_session_id,
            timeout=timeout,
            isolation_argv=isolation_argv,
            cancel_event=cancel_event,
            on_start=_on_start,
            log_path=log_path,
            extra_env=extra_env,
        )
        descendants_stopped = bool(getattr(result, "descendants_stopped", False))
        containment_ok = descendants_stopped
        _update_attempt_metadata(
            store,
            attempt_id,
            {"worker_containment_unconfirmed": not descendants_stopped},
        )
        with store.tx(immediate=True):
            store.execute(
                "UPDATE execution_attempts SET exit_code = ?, "
                "worker_session_id = ?, log_path = ? WHERE id = ?",
                (
                    result.exit_code,
                    result.session_id,
                    result.log_path,
                    attempt_id,
                ),
            )
        after = worktrees.capture_owned_workspace(
            store,
            runner,
            task_id=task_id,
            repository_id=str(repository["id"]),
            path=workspace,
            owner=owner,
        )
        if result.session_id:
            record_worker_session(
                store,
                session_id=result.session_id,
                task_id=task_id,
                attempt_id=attempt_id,
                workspace_path=workspace,
                model=model,
            )
            _merge_task_metadata(store, task_id, {"last_worker_session_id": result.session_id}, actor=identity)
        elapsed = time.monotonic() - started
        task_metadata = _metadata(get_task(store, task_id))
        _merge_task_metadata(
            store,
            task_id,
            {"worker_time_spent_seconds": float(task_metadata.get("worker_time_spent_seconds") or 0.0) + elapsed},
            actor=identity,
        )
        receipt = {
            "attempt_id": attempt_id,
            "session_id": result.session_id,
            "model": model,
            "exit_code": result.exit_code,
            "completed": result.completed,
            "failure_kind": result.failure_kind,
            "log_path": result.log_path,
            "log_artifact_id": result.log_artifact_id,
            "workspace_fingerprint": after.fingerprint,
            "changed_during_worker": after.fingerprint != state.fingerprint,
            "descendants_stopped": descendants_stopped,
            "containment": (
                "confirmed_stopped" if descendants_stopped else "unconfirmed"
            ),
            "tokens_unknown": True,
            "cost_unknown": True,
        }
        _update_attempt_metadata(store, attempt_id, {"worker_receipt": receipt})
        if result.completed:
            attempts.finish_attempt(
                store, attempt_id, status="succeeded", lease=task_lease, notes="worker completed", actor=identity
            )
            if mode == "implement":
                update_task(
                    store,
                    task_id,
                    stage="reviewing",
                    execution_status="idle",
                    waiting_reason=None,
                    next_action="review worker changes and run configured checks",
                    blocked_reason=None,
                    lease=task_lease,
                    actor=identity,
                )
            else:
                update_task(
                    store,
                    task_id,
                    execution_status="idle",
                    waiting_reason=None,
                    next_action="review investigation findings and create or update the plan",
                    blocked_reason=None,
                    lease=task_lease,
                    actor=identity,
                )
        else:
            finish_status = "interrupted" if result.failure_kind in ("cancelled", "timeout", "descendants_unconfirmed") else "failed"
            attempts.finish_attempt(
                store, attempt_id, status=finish_status, lease=task_lease,
                notes=f"worker {result.failure_kind}", actor=identity
            )
            update_task(
                store,
                task_id,
                execution_status="blocked",
                blocked_reason=f"worker {result.failure_kind or 'did not complete'}",
                waiting_reason=None,
                next_action="inspect worker log and retry with an explicit session or fixed configuration",
                lease=task_lease,
                actor=identity,
            )
        return receipt
    except Exception as exc:
        if attempt_id is not None:
            attempt = store.one("SELECT * FROM execution_attempts WHERE id = ?", (attempt_id,))
            if attempt is not None and attempt["status"] == "running":
                try:
                    attempts.finish_attempt(
                        store, attempt_id, status="failed", lease=task_lease,
                        notes=f"dispatch error: {exc}", actor=identity
                    )
                except Exception:
                    pass
            try:
                update_task(
                    store, task_id, execution_status="blocked",
                    blocked_reason=f"worker dispatch failed: {exc}",
                    waiting_reason=None,
                    next_action="inspect error/log and retry explicitly",
                    lease=task_lease, actor=identity,
                )
            except Exception:
                pass
        raise
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=5.0)
        if containment_ok:
            for lease in lease_objects:
                try:
                    leases.release(store, lease.ref)
                except Exception:
                    pass
        else:
            reason = (
                "worker process containment is unconfirmed; descendant processes "
                "may still be running and lease reconciliation is required"
            )
            if attempt_id is not None:
                try:
                    _update_attempt_metadata(
                        store,
                        attempt_id,
                        {
                            "worker_containment_unconfirmed": True,
                            "worker_reconciliation_required": reason,
                        },
                    )
                except Exception:
                    pass
            try:
                _merge_task_metadata(
                    store,
                    task_id,
                    {
                        "worker_containment_unconfirmed": True,
                        "worker_reconciliation_required": reason,
                    },
                    actor=identity,
                )
                update_task(
                    store,
                    task_id,
                    execution_status="blocked",
                    blocked_reason=reason,
                    waiting_reason=None,
                    next_action=(
                        "confirm the worker process group stopped and resolve lease "
                        "reconciliation before releasing slots or retrying"
                    ),
                    actor=identity,
                )
            except Exception:
                pass


def tick_once(
    core,
    runner,
    *,
    identity: str,
    owner: str,
    mode: str = "implement",
    model: str = DEFAULT_MODEL,
    agent: str = DEFAULT_AGENT,
    timeout: float = 1800.0,
    trusted_host: bool = False,
    isolation_argv: list[str] | None = None,
    opencode_executable: str = "opencode",
    extra_env: dict[str, str] | None = None,
) -> dict | None:
    """Claim and dispatch at most one queued task; never starts a daemon."""
    lease_owner = f"{owner}:{new_id('tick')}"
    claimed = queue.claim_next_queued_task(
        core.store, owner=lease_owner, ttl_seconds=3600
    )
    if claimed is None:
        return None
    task_id, lease_objects = claimed
    try:
        return dispatch_task(
            core,
            runner,
            task_id=task_id,
            identity=identity,
            owner=owner,
            mode=mode,
            model=model,
            agent=agent,
            timeout=timeout,
            trusted_host=trusted_host,
            isolation_argv=isolation_argv,
            leases_in=lease_objects,
            opencode_executable=opencode_executable,
            extra_env=extra_env,
        )
    except Exception as exc:
        unconfirmed = _containment_unconfirmed(core.store, task_id)
        if not unconfirmed:
            # No worker was spawned, or dispatch confirmed containment, so the
            # claimed slots are safe to release.
            for lease in lease_objects:
                try:
                    leases.release(core.store, lease.ref)
                except Exception:
                    pass
        try:
            if unconfirmed:
                blocked_reason = (
                    "worker containment unconfirmed; live process slots were kept "
                    f"for reconciliation: {exc}"
                )
                next_action = (
                    "confirm the worker process group stopped and resolve the "
                    "outstanding lease reconciliation before retrying"
                )
            else:
                blocked_reason = f"queue dispatch failed: {exc}"
                next_action = "inspect the worker error and retry explicitly"
            update_task(
                core.store,
                task_id,
                execution_status="blocked",
                blocked_reason=blocked_reason,
                waiting_reason=None,
                next_action=next_action,
            )
        except Exception:
            pass
        raise
