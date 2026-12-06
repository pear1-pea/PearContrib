"""Configured local command checks with real execution receipts."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import admission, evidence, worktrees
from .artifacts import ArtifactStore
from .authorization import Authorizer
from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .fingerprint import check_definition_fingerprint, check_row_fingerprint
from .gitops import GitState, capture_git_state
from .ids import canonical_json, new_id
from .leases import LeaseRef, validate_lease
from .plans import current_plan
from .repositories import get_repository
from .subprocess_runner import CommandRunner, environment_override_fingerprint
from .tasks import get_task
from .util import require_text, require_text_sequence
from .workspaces import record_workspace


def add_check_definition(
    store: Store,
    *,
    task_id: str,
    name: str,
    kind: str,
    command: list[str],
    timeout_seconds: int = 300,
    cwd: str | None = None,
    environment: Mapping[str, str] | None = None,
    expected: str = "pass",
    required: bool = True,
    actor: str = "engine",
) -> str:
    get_task(store, task_id)
    name = require_text(name, "name")
    kind = require_text(kind, "kind")
    commands = require_text_sequence(command, "command")
    if timeout_seconds <= 0:
        raise ValidationError("check timeout must be positive")
    if expected not in ("pass", "fail", "record"):
        raise ValidationError(f"invalid check expectation: {expected}")
    existing = store.one(
        "SELECT * FROM check_definitions WHERE task_id = ? AND name = ?",
        (task_id, name),
    )
    definition_id = str(existing["id"]) if existing else new_id("checkdef")
    new_fingerprint = check_definition_fingerprint(
        definition_id=definition_id,
        name=name,
        kind=kind,
        command=commands,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        environment_overrides=environment,
        expected=expected,
        required=required,
    )
    definition_changed = (
        existing is not None and check_row_fingerprint(existing) != new_fingerprint
    )
    now = store.now_text()
    with store.tx(immediate=True):
        if existing:
            store.execute(
                """
                UPDATE check_definitions
                   SET kind = ?, command_json = ?, cwd = ?, timeout_seconds = ?,
                       environment_json = ?, expected = ?, required = ?, updated_at = ?
                 WHERE id = ?
                """,
                (
                    kind,
                    canonical_json(commands),
                    cwd,
                    timeout_seconds,
                    canonical_json(dict(environment or {})),
                    expected,
                    int(bool(required)),
                    now,
                    definition_id,
                ),
            )
        else:
            store.execute(
                """
                INSERT INTO check_definitions(id, task_id, name, kind, command_json,
                                              cwd, timeout_seconds, environment_json,
                                              expected, required, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    definition_id,
                    task_id,
                    name,
                    kind,
                    canonical_json(commands),
                    cwd,
                    timeout_seconds,
                    canonical_json(dict(environment or {})),
                    expected,
                    int(bool(required)),
                    now,
                    now,
                ),
            )
        if definition_changed:
            for row in store.all(
                "SELECT id, metadata_json FROM checks WHERE task_id = ? "
                "AND status IN ('passed', 'failed', 'running')",
                (task_id,),
            ):
                try:
                    metadata = json.loads(row["metadata_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    metadata = {}
                if metadata.get("check_definition_id") == definition_id:
                    store.execute(
                        "UPDATE checks SET status = 'stale', "
                        "status_reason = 'check definition changed' WHERE id = ?",
                        (row["id"],),
                    )
        record_event(
            store,
            "check_definition",
            definition_id,
            "check_definition.saved",
            task_id=task_id,
            payload={
                "name": name,
                "kind": kind,
                "definition_fingerprint": new_fingerprint,
                "changed": definition_changed,
            },
            actor=actor,
        )
    return definition_id


def get_check_definition(store: Store, task_id: str, name: str):
    row = store.one(
        "SELECT * FROM check_definitions WHERE task_id = ? AND name = ?",
        (task_id, name),
    )
    if row is None:
        raise NotFoundError(f"check definition not found: {name}")
    return row


def list_check_definitions(store: Store, task_id: str) -> list:
    return store.all(
        "SELECT * FROM check_definitions WHERE task_id = ? ORDER BY name", (task_id,)
    )


def _record_state(store: Store, task_id: str, state: GitState, owner: str) -> None:
    record_workspace(
        store,
        task_id=task_id,
        path=state.root,
        base_sha=state.base_sha,
        head_sha=state.head_sha or "UNBORN",
        untracked_fingerprint=state.untracked_fingerprint,
        environment_fingerprint=state.environment_fingerprint,
        tracked_diff_hash=state.tracked_diff_hash,
        index_diff_hash=state.index_diff_hash,
        base_ref=state.branch,
        dirty=state.dirty,
        content_complete=state.content_complete,
        actor=owner,
    )


@dataclass(frozen=True)
class CheckRun:
    check_id: str
    status: str
    exit_code: int
    fingerprint: str
    changed: bool
    timed_out: bool
    log_artifact_id: str
    descendants_stopped: bool = True


def run_check(
    store: Store,
    runner: CommandRunner,
    artifacts: ArtifactStore,
    authorizer: Authorizer,
    *,
    task_id: str,
    name: str,
    identity: str,
    lease: LeaseRef,
    worktree_path: str | Path,
    owner: str,
    plan_id: str | None = None,
    environment: Mapping[str, str] | None = None,
    actor: str = "engine",
) -> CheckRun:
    """Execute a configured command under grant, lease, and fingerprint checks."""
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    definition = get_check_definition(store, task_id, name)
    command = json.loads(definition["command_json"])
    definition_env = json.loads(definition["environment_json"] or "{}")
    if environment:
        definition_env.update({str(key): str(value) for key, value in environment.items()})
    configured_cwd = definition["cwd"]
    worktree = Path(worktree_path).expanduser().resolve()
    cwd = worktree if not configured_cwd else (worktree / configured_cwd).resolve()
    if not cwd.is_relative_to(worktree):
        raise ValidationError("check cwd escapes the registered worktree")
    if not cwd.is_dir():
        raise ValidationError(f"check cwd does not exist: {cwd}")
    worktrees.assert_worktree_owned(
        store,
        task_id=task_id,
        repository_id=str(repository["id"]),
        path=worktree,
        owner=owner,
    )
    # Workspace fingerprints use the ambient base environment only, so a check
    # run with custom definition overrides can still match a later publication
    # capture. The explicit overrides are bound separately below.
    before = capture_git_state(runner, worktree)
    if before.truncated or not before.content_complete:
        raise ValidationError(
            "workspace content cannot be captured completely; refusing to certify check"
        )
    _record_state(store, task_id, before, owner)
    plan = current_plan(store, task_id) if plan_id is None else store.one(
        "SELECT * FROM plans WHERE id = ?", (plan_id,)
    )
    plan_id_value = str(plan["id"]) if plan is not None else None
    # Include per-run overrides in the receipt fingerprint. If they are not
    # also stored in the definition, publication validation will report the
    # check as stale instead of silently accepting different execution config.
    definition_fingerprint = check_definition_fingerprint(
        definition_id=str(definition["id"]),
        name=str(definition["name"]),
        kind=str(definition["kind"]),
        command=command,
        cwd=definition["cwd"],
        timeout_seconds=int(definition["timeout_seconds"]),
        environment_overrides=definition_env,
        expected=str(definition["expected"]),
        required=bool(definition["required"]),
    )
    override_fingerprint = environment_override_fingerprint(definition_env)
    authorizer.require(
        identity=identity,
        action="local_execute",
        repository_id=str(repository["id"]),
        task_id=task_id,
        plan_id=plan_id_value,
        subject_fingerprint=before.fingerprint,
    )
    with store.tx(immediate=True):
        admission.admit_work(store, lease, task_id)

    result = runner.run(
        command,
        cwd=str(cwd),
        timeout=int(definition["timeout_seconds"]),
        env=definition_env,
    )
    after = capture_git_state(runner, worktree)
    changed = before.fingerprint != after.fingerprint
    truncated = (
        before.truncated
        or after.truncated
        or not before.content_complete
        or not after.content_complete
    )
    cancelled = bool(getattr(result, "cancelled", False))
    descendants_stopped = bool(getattr(result, "descendants_stopped", True))
    descendants_terminated = bool(getattr(result, "descendants_terminated", False))
    process_group_isolated = bool(getattr(result, "process_group_isolated", True))
    lease_problem = None
    try:
        validate_lease(store, lease)
    except Exception as exc:  # lease expired or was fenced during execution
        lease_problem = str(exc)
    if changed:
        status = "stale"
        reason = "workspace fingerprint changed during check execution"
    elif truncated:
        status = "stale"
        reason = "workspace content was not completely capturable during check execution"
    elif not descendants_stopped:
        status = "stale"
        reason = "command descendants could not be confirmed stopped"
    elif lease_problem is not None:
        status = "stale"
        reason = f"lease invalid during check execution: {lease_problem}"
    elif cancelled:
        status = "failed"
        reason = "command cancelled"
    elif result.timed_out:
        status = "failed"
        reason = "command timed out"
    elif result.returncode == 127:
        status = "failed"
        reason = "command could not be started"
    elif result.returncode == 0:
        status = "passed"
        reason = None
    else:
        status = "failed"
        reason = f"command exited {result.returncode}"
    environment_failure = status in ("failed", "blocked") and (
        result.timed_out or result.returncode == 127
    )
    log = (
        f"$ {' '.join(result.argv)}\n"
        f"cwd: {result.cwd}\n"
        f"exit: {result.returncode} timed_out={result.timed_out} "
        f"cancelled={cancelled}\n"
        f"descendants_stopped: {descendants_stopped} "
        f"terminated={descendants_terminated}\n"
        f"definition_fingerprint: {definition_fingerprint}\n"
        f"before_fingerprint: {before.fingerprint}\n"
        f"after_fingerprint: {after.fingerprint}\n"
        f"changed: {changed}\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}\n"
    )
    with store.tx(immediate=True):
        for previous in store.all(
            "SELECT id, metadata_json FROM checks WHERE task_id = ? "
            "AND status IN ('passed', 'failed')",
            (task_id,),
        ):
            try:
                previous_metadata = json.loads(previous["metadata_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                previous_metadata = {}
            if (
                previous_metadata.get("check_definition_id")
                == str(definition["id"])
                and previous_metadata.get("check_definition_fingerprint")
                != definition_fingerprint
            ):
                store.execute(
                    "UPDATE checks SET status = 'stale', "
                    "status_reason = 'execution configuration changed' WHERE id = ?",
                    (previous["id"],),
                )
    log_id = store_artifacts(artifacts, log)
    check_id = evidence.record_check(
        store,
        task_id=task_id,
        name=name,
        kind=str(definition["kind"]),
        status=status,
        expected=str(definition["expected"]),
        commands=command,
        exit_code=result.returncode,
        log_artifact_id=log_id,
        reason=reason,
        plan_id=plan_id_value,
        subject_fingerprint=before.fingerprint,
        environment_failure=environment_failure,
        started_at=result.started_at,
        finished_at=result.ended_at,
        metadata={
            "check_definition_id": str(definition["id"]),
            "check_definition_fingerprint": definition_fingerprint,
            "execution_environment_override_fingerprint": override_fingerprint,
            "execution_environment_override_keys": sorted(definition_env),
            "cwd": result.cwd,
            # Relative identity keeps separate clones/worktrees comparable
            # without treating host-specific absolute paths as the test identity.
            "workspace_relative_cwd": str(cwd.relative_to(worktree)),
            "duration_seconds": result.duration_seconds,
            "timed_out": result.timed_out,
            "cancelled": cancelled,
            "truncated": result.truncated,
            "descendants_stopped": descendants_stopped,
            "process_group_isolated": process_group_isolated,
            "before_fingerprint": before.fingerprint,
            "after_fingerprint": after.fingerprint,
            "changed_during_check": changed,
            "environment_keys": sorted(definition_env),
            "environment_fingerprint": before.environment_fingerprint,
        },
        actor=actor,
    )
    if status == "passed" and str(definition["kind"]) == "fixed":
        from .pairings import auto_pair_bug_result

        auto_pair_bug_result(store, check_id, artifacts)
    if changed:
        _record_state(store, task_id, after, owner)
    return CheckRun(
        check_id=check_id,
        status=status,
        exit_code=result.returncode,
        fingerprint=before.fingerprint,
        changed=changed,
        timed_out=result.timed_out,
        log_artifact_id=log_id,
        descendants_stopped=descendants_stopped,
    )


def store_artifacts(artifact_store, text: str) -> str:
    return artifact_store.put_bytes(
        text.encode("utf-8"), media_type="text/plain", original_name="check.log"
    )
