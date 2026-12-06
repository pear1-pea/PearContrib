"""CLI handlers for discovery, tasks, plans, workspaces, checks, and reviews."""

from __future__ import annotations

import shlex
from dataclasses import asdict

from . import (
    check_runner,
    leases,
    lifecycle,
    plans,
    prune,
    reviews,
    snapshots,
    tasks,
    worktrees,
)
from .errors import ValidationError
from .github import GhClient
from .publication import evaluate_publication_readiness
from .repositories import create_repository
from .service import Core
from .snapshots import latest_snapshot
from .subprocess_runner import CommandRunner
from .workspaces import latest_workspace


def _repo_id(core: Core, owner: str, name: str) -> str:
    row = core.store.one(
        "SELECT * FROM repositories WHERE provider = 'github' AND owner = ? AND name = ?",
        (owner, name),
    )
    if row is None:
        raise ValidationError(f"repository not registered: {owner}/{name}")
    return str(row["id"])


def _split_repo(value: str) -> tuple[str, str]:
    if "/" not in value:
        raise ValidationError("--repo must be OWNER/NAME")
    owner, name = value.split("/", 1)
    if not owner or not name:
        raise ValidationError("--repo must be OWNER/NAME")
    return owner, name


def _parse_environment(values) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in values or []:
        key, separator, value = str(item).partition("=")
        if not separator or not key:
            raise ValidationError(f"--env must be KEY=VALUE, got {item!r}")
        result[key] = value
    return result


def _task(core: Core, task_id: str):
    return tasks.get_task(core.store, task_id)


def _latest_worktree_or_error(core: Core, task_id: str, owner: str):
    row = worktrees.latest_worktree(core.store, task_id, owner)
    if row is None:
        raise ValidationError(
            f"no registered worktree for task {task_id} and owner {owner!r}"
        )
    return row


def _fingerprint(core: Core, task_id: str) -> str:
    workspace = latest_workspace(core.store, task_id)
    if workspace is None:
        raise ValidationError("no captured workspace fingerprint for this task")
    return str(workspace["fingerprint"])


def repo_add(core: Core, args, **_):
    repository_id = create_repository(
        core.store,
        owner=args.owner,
        name=args.name,
        github_id=args.github_id,
        default_branch=args.default_branch,
    )
    return {"repository_id": repository_id}


def repo_list(core: Core, args, **_):
    rows = core.store.all("SELECT * FROM repositories ORDER BY owner, name")
    return {"repositories": [dict(row) for row in rows]}


def repo_prune(core: Core, args, *, runner: CommandRunner, **_):
    return prune.prune_repositories(
        core.store,
        runner,
        stale_days=args.stale_days,
        apply=not getattr(args, "dry_run", True),
        repository_ids=args.repository_ids,
    )


def discover(core: Core, args, *, gh: GhClient, **_):
    owner, name = _split_repo(args.repo)
    result = lifecycle.discover_issue(
        core.store, gh, owner=owner, name=name, number=args.issue
    )
    if args.create_task:
        if not args.kind:
            raise ValidationError("--kind is required with --create-task")
        lifecycle.triage_candidate(
            core.store,
            result["candidate_id"],
            verdict="ready",
            rationale="explicit user requested task creation",
        )
        result["task_id"] = lifecycle.create_task_from_candidate(
            core.store, result["candidate_id"], kind=args.kind
        )
    return result


def triage(core: Core, args, **_):
    lifecycle.triage_candidate(
        core.store,
        args.candidate,
        verdict=args.verdict,
        rationale=args.rationale,
        revisit_after=args.revisit_after,
    )
    return {"candidate_id": args.candidate, "verdict": args.verdict}


def task_create(core: Core, args, **_):
    if args.candidate:
        task_id = lifecycle.create_task_from_candidate(
            core.store,
            args.candidate,
            kind=args.kind,
            title=args.title,
            priority=args.priority,
        )
    else:
        task_id = tasks.create_task(
            core.store,
            repository_id=args.repository_id,
            kind=args.kind,
            title=args.title,
            priority=args.priority,
            stage="triaged",
            execution_status="idle",
            next_action="investigate repository context and overlapping work",
        )
    return {"task_id": task_id}


def task_list(core: Core, args, **_):
    rows = tasks.list_tasks(
        core.store,
        repository_id=args.repository_id,
        stage=args.stage,
    )
    return {"tasks": [dict(row) for row in rows]}


def task_show(core: Core, args, **_):
    return lifecycle.status_report(core.store, args.task_id)


def task_advance(core: Core, args, *, gh: GhClient, **_):
    task = _task(core, args.task_id)
    if args.stage == "implementing":
        lifecycle.investigate_task(core.store, gh, task_id=args.task_id)
        freshness = lifecycle.observation_freshness(core.store, args.task_id)
        if not freshness["fresh"]:
            raise ValidationError(
                "dedup/policy observations are missing, stale, or incomplete; "
                "run investigate and resolve overlap before implementation"
            )
        dedup_snapshot = snapshots.latest_snapshot(core.store, args.task_id, "dedup")
        if dedup_snapshot is not None and int(dedup_snapshot["item_count"]) > 0:
            overlap = snapshots.latest_overlap(core.store, args.task_id)
            expected_source = f"dedup:{dedup_snapshot['id']}"
            if overlap is None or overlap["source"] != expected_source:
                raise ValidationError(
                    "overlap disposition required: run `overlap` with duplicate, "
                    "partial, or continue_with_reason before implementation"
                )
            if overlap["disposition"] == "duplicate":
                raise ValidationError(
                    "overlap is marked duplicate; do not implement this task"
                )
        current = _task(core, args.task_id)
        if current["stage"] in ("triaged", "investigating"):
            tasks.update_task(
                core.store,
                args.task_id,
                stage="planning",
                next_action="implement the accepted plan",
            )
    tasks.update_task(
        core.store,
        args.task_id,
        stage=args.stage,
        next_action=args.next_action or task["next_action"] or f"continue at {args.stage}",
    )
    return {"task_id": args.task_id, "stage": args.stage}


def workspace_record(core: Core, args, *, runner: CommandRunner, **_):
    task = _task(core, args.task_id)
    registration_id = worktrees.register_worktree(
        core.store,
        task_id=args.task_id,
        repository_id=str(task["repository_id"]),
        path=args.path,
        owner=args.owner,
        base_ref=args.base_ref,
    )
    state = worktrees.capture_owned_workspace(
        core.store,
        runner,
        task_id=args.task_id,
        repository_id=str(task["repository_id"]),
        path=args.path,
        owner=args.owner,
    )
    return {
        "registration_id": registration_id,
        "fingerprint": state.fingerprint,
        "git": state.as_dict(),
    }


def workspace_list(core: Core, args, **_):
    rows = core.store.all(
        "SELECT * FROM worktree_registrations WHERE task_id = ? ORDER BY created_at DESC",
        (args.task_id,),
    )
    return {"worktrees": [dict(row) for row in rows]}


def workspace_release(core: Core, args, **_):
    worktrees.release_worktree(core.store, args.registration_id)
    return {"released": args.registration_id}


def investigate(core: Core, args, *, gh: GhClient, **_):
    return lifecycle.investigate_task(
        core.store,
        gh,
        task_id=args.task_id,
        dedup_query=args.query,
    )


def overlap(core: Core, args, **_):
    disposition_id = lifecycle.record_overlap(
        core.store,
        task_id=args.task_id,
        disposition=args.disposition,
        reason=args.reason,
        source=args.source,
    )
    return {"overlap_id": disposition_id, "disposition": args.disposition}


def plan_show(core: Core, args, **_):
    task = _task(core, args.task_id)
    current = plans.current_plan(core.store, args.task_id)
    versions = plans.list_plans(core.store, args.task_id)
    return {
        "task_id": args.task_id,
        "current": dict(current) if current else None,
        "criteria": [dict(row) for row in plans.get_criteria(core.store, str(current["id"]))] if current else [],
        "versions": [dict(row) for row in versions],
    }


def plan_create(core: Core, args, **_):
    criteria = []
    for item in args.criterion:
        statement, _, check_kind = item.partition("|")
        criteria.append(
            {"statement": statement, "check_kind": check_kind or None, "required": True}
        )
    if not criteria:
        raise ValidationError("at least one --criterion is required")
    plan_id = plans.create_plan(
        core.store,
        task_id=args.task_id,
        scope=args.scope,
        criteria=criteria,
        summary=args.summary,
    )
    return {"plan_id": plan_id, "status": "draft"}


def plan_accept(core: Core, args, **_):
    plan = plans.get_plan(core.store, args.plan_id)
    plans.accept_plan(core.store, args.plan_id, accepted_by=args.by)
    task = _task(core, str(plan["task_id"]))
    if task["stage"] in ("triaged", "investigating"):
        tasks.update_task(
            core.store,
            str(plan["task_id"]),
            stage="planning",
            next_action="implement the accepted plan",
        )
    else:
        tasks.update_task(
            core.store,
            str(plan["task_id"]),
            next_action="implement the accepted plan",
        )
    return {"plan_id": args.plan_id, "status": "accepted"}


def check_add(core: Core, args, **_):
    command = shlex.split(args.command)
    definition_id = check_runner.add_check_definition(
        core.store,
        task_id=args.task_id,
        name=args.name,
        kind=args.kind,
        command=command,
        timeout_seconds=args.timeout,
        cwd=args.cwd,
        environment=_parse_environment(getattr(args, "env", None)),
        expected=args.expected,
        required=not args.optional,
    )
    return {"check_definition_id": definition_id, "command": command}


def check_list(core: Core, args, **_):
    rows = check_runner.list_check_definitions(core.store, args.task_id)
    return {"check_definitions": [dict(row) for row in rows]}


def check_run(core: Core, args, *, runner: CommandRunner, **_):
    task = _task(core, args.task_id)
    worktree = (
        args.worktree
        if args.worktree
        else _latest_worktree_or_error(core, args.task_id, args.owner)["path"]
    )
    acquired = leases.acquire_work_leases(
        core.store, args.task_id, args.owner, 900
    )
    release_safely = True
    try:
        result = check_runner.run_check(
            core.store,
            runner,
            core.artifacts,
            core.authorizer,
            task_id=args.task_id,
            name=args.name,
            identity=args.identity,
            lease=next(
                lease.ref for lease in acquired if lease.resource == f"task:{args.task_id}"
            ),
            worktree_path=worktree,
            owner=args.owner,
            environment=_parse_environment(getattr(args, "env", None)),
        )
        release_safely = result.descendants_stopped
        return asdict(result)
    finally:
        if release_safely:
            for lease in acquired:
                try:
                    leases.release(core.store, lease.ref)
                except Exception:
                    pass


def verify(core: Core, args, *, gh: GhClient, **_):
    if args.refresh:
        lifecycle.investigate_task(
            core.store, gh, task_id=args.task_id, dedup_query=args.query
        )
    task = _task(core, args.task_id)
    if task["stage"] == "implementing":
        tasks.update_task(
            core.store,
            args.task_id,
            stage="verifying",
            next_action="run required checks and record a review",
        )
    result = evaluate_publication_readiness(
        core.store,
        core.authorizer,
        task_id=args.task_id,
        identity=args.identity,
    )
    current = plans.current_plan(core.store, args.task_id)
    return {
        "ready": result.ready,
        "blockers": result.blockers,
        "details": result.details,
        "plan_id": str(current["id"]) if current else None,
        "snapshots": {
            kind: (
                {
                    "complete": bool(row["complete"]),
                    "unknown_reason": row["unknown_reason"],
                }
                if (row := latest_snapshot(core.store, args.task_id, kind))
                else None
            )
            for kind in ("dedup", "policy")
        },
    }


def review_record(core: Core, args, **_):
    task = _task(core, args.task_id)
    plan = plans.current_plan(core.store, args.task_id)
    if plan is None:
        raise ValidationError("no accepted plan to review")
    fingerprint = args.fingerprint or _fingerprint(core, args.task_id)
    review_id = reviews.create_review(
        core.store,
        task_id=args.task_id,
        plan_id=str(plan["id"]),
        reviewer=args.reviewer,
        decision=args.decision,
        subject_fingerprint=fingerprint,
        summary=args.summary,
    )
    return {"review_id": review_id, "decision": args.decision, "fingerprint": fingerprint}


def review_list(core: Core, args, **_):
    rows = reviews.list_reviews(core.store, args.task_id)
    return {"reviews": [dict(row) for row in rows]}


def review_item_list(core: Core, args, **_):
    rows = core.store.all(
        "SELECT * FROM review_items WHERE task_id = ? ORDER BY created_at", (args.task_id,)
    )
    return {"review_items": [dict(row) for row in rows]}


def review_item_mark(core: Core, args, **_):
    from .sync import mark_review_item

    mark_review_item(core.store, args.item_id, state=args.state)
    return {"item_id": args.item_id, "state": args.state}


def dispatch(core: Core, args, *, runner: CommandRunner, gh: GhClient):
    from . import cli_actions2, cli_actions3

    handlers = {
        "discover_search": cli_actions3.discover_search,
        "candidate_list": cli_actions3.candidate_list,
        "candidate_show": cli_actions3.candidate_show,
        "candidate_revisit": cli_actions3.candidate_revisit,
        "workspace_prepare": cli_actions3.workspace_prepare,
        "destination_show": cli_actions3.destination_show,
        "fork_create": cli_actions3.fork_create,
        "commit_scoped": cli_actions3.commit_scoped,
        "worker_run": cli_actions3.worker_run,
        "worker_tick": cli_actions3.worker_tick,
        "worker_resume": cli_actions3.worker_resume,
        "worker_stop": cli_actions3.worker_stop,
        "check_classify": cli_actions3.check_classify,
        "check_pair": cli_actions3.check_pair,
        "check_pair_list": cli_actions3.check_pair_list,
        "check_show": cli_actions3.check_show,
        "repo_add": repo_add,
        "repo_list": repo_list,
        "repo_prune": repo_prune,
        "discover": discover,
        "triage": triage,
        "task_create": task_create,
        "task_list": task_list,
        "task_show": task_show,
        "task_advance": task_advance,
        "workspace_record": workspace_record,
        "workspace_list": workspace_list,
        "workspace_release": workspace_release,
        "investigate": investigate,
        "overlap": overlap,
        "plan_show": plan_show,
        "plan_create": plan_create,
        "plan_accept": plan_accept,
        "check_add": check_add,
        "check_list": check_list,
        "check_run": check_run,
        "verify": verify,
        "review_record": review_record,
        "review_list": review_list,
        "review_item_list": review_item_list,
        "review_item_mark": review_item_mark,
        "doctor": cli_actions2.doctor,
        "recover": cli_actions2.recover,
        "backup": cli_actions2.backup,
        "deliver": cli_actions2.deliver,
        "status": cli_actions2.status,
        "comment": cli_actions2.comment,
        "sync": cli_actions2.sync,
        "monitor_release": cli_actions2.monitor_release,
        "resume": cli_actions2.resume,
        "pause": cli_actions2.pause,
        "cancel": cli_actions2.cancel,
        "archive": cli_actions2.archive,
        "export": cli_actions2.export,
        "grant_create": cli_actions2.grant_create,
        "grant_list": cli_actions2.grant_list,
        "grant_revoke": cli_actions2.grant_revoke,
        "operations_list": cli_actions2.operations_list,
        "operations_reconcile": cli_actions2.operations_reconcile,
    }
    handler = handlers.get(args.handler)
    if handler is None:
        raise ValidationError(f"unimplemented command: {args.handler}")
    return handler(core, args, runner=runner, gh=gh)
