"""CLI handlers for publication, sync, export, grants, and operations."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from . import leases, lifecycle, operation_recovery, publish, snapshots, worker, worktrees
from .doctor import run_doctor
from .errors import ValidationError
from .export import json_report, markdown_report
from .fsutil import atomic_write_text
from .github import GhClient
from .gitops import capture_git_state
from .repositories import get_repository
from .service import Core
from .subprocess_runner import CommandRunner
from .sync import sync_task
from .tasks import archive_task, get_task


def _task(core: Core, task_id: str):
    return get_task(core.store, task_id)


def _worktree(core: Core, task_id: str, owner: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    row = worktrees.latest_worktree(core.store, task_id, owner)
    if row is None:
        raise ValidationError(f"no registered worktree for task {task_id} and {owner!r}")
    return str(row["path"])


def _delivery_paths(args) -> list[str] | None:
    values: list[str] = []
    for group in (getattr(args, "paths", None), getattr(args, "path_batch", None)):
        if isinstance(group, str):
            values.append(group)
        elif group:
            values.extend(str(item) for item in group)
    return values or None


def doctor(core: Core, args, *, gh: GhClient, **_):
    report = run_doctor(core.store, core.artifacts)
    report["github"] = gh.auth_status()
    if not report["github"]["authenticated"]:
        report["warnings"].append(
            "GitHub adapter is unavailable/unauthenticated: "
            + str(report["github"].get("blocker") or "not logged in")
        )
    report["version"] = __import__("pearcontrib").__version__
    return report


def recover(core: Core, args, **_):
    return asdict(core.recover())


def backup(core: Core, args, **_):
    result = core.backup_now()
    return {"backup": str(result.path), "manifest": result.manifest}


def deliver(core: Core, args, *, runner: CommandRunner, gh: GhClient, **_):
    task = _task(core, args.task_id)
    repository = get_repository(core.store, str(task["repository_id"]))
    if not args.dry_run:
        lifecycle.upsert_github_repository(
            core.store,
            gh,
            str(repository["owner"]),
            str(repository["name"]),
        )
        repository = get_repository(core.store, str(task["repository_id"]))
    worktree = _worktree(core, args.task_id, args.owner, args.worktree)
    state = capture_git_state(runner, worktree)
    branch = args.branch or state.branch
    if not branch:
        raise ValidationError("worktree is detached; pass --branch")
    base = args.base or repository["default_branch"] or "main"
    title = args.title or task["title"]
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    else:
        body = args.body or ""
    if not body.strip():
        raise ValidationError("delivery requires --body or --body-file")
    if args.dry_run:
        return publish.publish(
            core, gh, runner, task_id=args.task_id, identity=args.identity,
            worktree_path=worktree, owner=args.owner, branch=branch, base=base,
            title=title, body=body, lease=None, plan_id=None,
            push=not args.no_push, create_pr=not args.no_pr,
            commit=args.commit, commit_message=args.commit_message,
            paths=_delivery_paths(args),
            expected_remote_sha=args.expected_remote_sha,
            draft=getattr(args, "draft", False), dry_run=True,
            head_owner=args.head_owner, remote=args.remote,
        )
    if not args.no_refresh:
        lifecycle.investigate_task(core.store, gh, task_id=args.task_id)
    acquired = leases.acquire_work_leases(core.store, args.task_id, args.owner, 1800)
    try:
        task_lease = next(
            lease.ref for lease in acquired if lease.resource == f"task:{args.task_id}"
        )
        return publish.publish(
            core, gh, runner, task_id=args.task_id, identity=args.identity,
            worktree_path=worktree, owner=args.owner, branch=branch, base=base,
            title=title, body=body, lease=task_lease,
            push=not args.no_push, create_pr=not args.no_pr,
            commit=args.commit, commit_message=args.commit_message,
            paths=_delivery_paths(args),
            expected_remote_sha=args.expected_remote_sha,
            draft=getattr(args, "draft", False), dry_run=False,
            head_owner=args.head_owner, remote=args.remote,
        )
    finally:
        for lease in acquired:
            try:
                leases.release(core.store, lease.ref)
            except Exception:
                pass


def status(core: Core, args, **_):
    return lifecycle.status_report(core.store, args.task_id)


def comment(core: Core, args, *, gh: GhClient, **_):
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    else:
        body = args.body or ""
    if not body.strip():
        raise ValidationError("comment requires --body or --body-file")
    acquired = leases.acquire_work_leases(core.store, args.task_id, args.identity, 600)
    try:
        lease = next(
            lease.ref for lease in acquired if lease.resource == f"task:{args.task_id}"
        )
        return publish.comment_on_pr(
            core,
            gh,
            task_id=args.task_id,
            identity=args.identity,
            lease=lease,
            pr_number=args.pr,
            body=body,
            fingerprint=args.fingerprint,
        )
    finally:
        for lease in acquired:
            try:
                leases.release(core.store, lease.ref)
            except Exception:
                pass


def sync(core: Core, args, *, gh: GhClient, **_):
    return sync_task(
        core.store,
        gh,
        task_id=args.task_id,
        monitor_owner=args.owner,
        pr_number=args.pr,
        dry_run=args.dry_run,
    )


def monitor_release(core: Core, args, **_):
    snapshots.release_monitor(core.store, args.scope, owner=args.owner)
    return {"scope": args.scope, "released": True}


def resume(core: Core, args, *, gh: GhClient, **_):
    if not args.no_refresh and (
        args.refresh or lifecycle.long_paused(core.store, args.task_id)
    ):
        lifecycle.investigate_task(
            core.store, gh, task_id=args.task_id, dedup_query=args.query
        )
    lifecycle.resume_task(core.store, args.task_id, next_action=args.next_action)
    return lifecycle.status_report(core.store, args.task_id)


def pause(core: Core, args, **_):
    stopped = worker.terminate_active_attempt(
        core.store, args.task_id, reason=args.reason
    )
    lifecycle.pause_task(core.store, args.task_id, reason=args.reason)
    return {
        "task_id": args.task_id,
        "execution_status": "paused",
        "worker_stop": stopped,
    }


def cancel(core: Core, args, **_):
    stopped = worker.terminate_active_attempt(
        core.store, args.task_id, reason=args.reason
    )
    lifecycle.cancel_task(core.store, args.task_id, reason=args.reason)
    return {
        "task_id": args.task_id,
        "outcome": "withdrawn",
        "worker_stop": stopped,
    }


def archive(core: Core, args, **_):
    archive_task(core.store, args.task_id, outcome=args.outcome)
    leases.release_task_work_leases(core.store, args.task_id)
    return {"task_id": args.task_id, "outcome": args.outcome}


def export(core: Core, args, **_):
    if args.format == "json":
        text = json_report(core.store, args.task_id)
    else:
        text = markdown_report(core.store, args.task_id)
    if args.output:
        atomic_write_text(Path(args.output).expanduser(), text)
        return {"exported": str(Path(args.output).expanduser()), "format": args.format}
    return text


def grant_create(core: Core, args, **_):
    target = json.loads(args.target_json) if args.target_json else None
    grant_id = core.authorizer.grant(
        identity=args.identity,
        repository_id=args.repository_id,
        actions=args.actions,
        task_id=args.task,
        plan_id=args.plan,
        subject_fingerprint=args.fingerprint,
        target=target,
        expires_at=args.expires,
        created_by=args.identity,
        reason="CLI grant",
    )
    return {"grant_id": grant_id}


def grant_list(core: Core, args, **_):
    if args.task:
        rows = core.store.all(
            "SELECT g.*, (SELECT GROUP_CONCAT(action) FROM grant_actions ga "
            "WHERE ga.grant_id = g.id) AS actions FROM grants g "
            "WHERE g.task_id = ? ORDER BY g.created_at DESC",
            (args.task,),
        )
    else:
        rows = core.store.all(
            "SELECT g.*, (SELECT GROUP_CONCAT(action) FROM grant_actions ga "
            "WHERE ga.grant_id = g.id) AS actions FROM grants g "
            "ORDER BY g.created_at DESC"
        )
    return {"grants": [dict(row) for row in rows]}


def grant_revoke(core: Core, args, **_):
    core.authorizer.revoke(args.grant_id)
    return {"grant_id": args.grant_id, "revoked": True}


def operations_list(core: Core, args, **_):
    rows = operation_recovery.list_operations(core.store, args.task)
    return {"operations": [dict(row) for row in rows]}


def operations_reconcile(core: Core, args, **_):
    try:
        receipt = json.loads(args.receipt)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"--receipt must be a JSON object: {exc}") from exc
    if not isinstance(receipt, dict):
        raise ValidationError("--receipt must be a JSON object")
    operation_recovery.reconcile_operation(
        core.store,
        core.authorizer,
        args.operation_id,
        identity=args.identity,
        receipt=receipt,
        resolution=args.resolution,
    )
    return {"operation_id": args.operation_id, "state": "reconciled"}
