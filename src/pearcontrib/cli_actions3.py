"""CLI handlers for phase-3 discovery, worker, bootstrap, fork, and pairing."""

from __future__ import annotations

import json

from . import bootstrap, discovery, forks, leases, lifecycle, pairings, publish, worker
from .errors import ValidationError
from .github import GhClient
from .repositories import assess_candidate, get_candidate
from .service import Core
from .subprocess_runner import CommandRunner
from .tasks import get_task


def _repo_id(core: Core, owner: str, name: str) -> str:
    row = core.store.one(
        "SELECT * FROM repositories WHERE provider = 'github' AND owner = ? AND name = ?",
        (owner, name),
    )
    if row is None:
        raise ValidationError(f"repository not registered: {owner}/{name}")
    return str(row["id"])


def discover_search(core: Core, args, *, gh: GhClient, **_):
    owner, name = args.repo.split("/", 1)
    return discovery.screen_issues(
        core.store,
        gh,
        owner=owner,
        name=name,
        query=args.query or "",
        state=args.state,
        limit=args.limit,
    )


def candidate_list(core: Core, args, **_):
    if getattr(args, "repository_id", None):
        repository_id = args.repository_id
    elif getattr(args, "repo", None):
        repository_id = _repo_id(core, *args.repo.split("/", 1))
    else:
        raise ValidationError("candidate list requires --repository-id or --repo")
    return {
        "candidates": discovery.candidate_listing(
            core.store, repository_id, args.status
        )
    }


def candidate_show(core: Core, args, **_):
    return discovery.candidate_detail(core.store, args.candidate_id)


def candidate_revisit(core: Core, args, **_):
    assess_candidate(
        core.store,
        args.candidate_id,
        verdict="revisit",
        rationale=args.rationale,
        revisit_after=args.revisit_after,
    )
    return {"candidate_id": args.candidate_id, "status": "revisit"}


def workspace_prepare(core: Core, args, *, runner: CommandRunner, **_):
    task = get_task(core.store, args.task_id)
    repository_id = str(task["repository_id"])
    if args.from_worktree:
        result = bootstrap.prepare_worktree_destination(
            core.store,
            runner,
            task_id=args.task_id,
            repository_id=repository_id,
            repository_path=args.source,
            destination=args.destination,
            branch=args.branch,
            base_ref=args.base_ref,
            owner=args.owner,
            remote=args.remote,
            head_owner=args.head_owner,
            head_repository=args.head_repository,
            base_branch=args.base_branch,
        )
    else:
        result = bootstrap.prepare_clone_destination(
            core.store,
            runner,
            task_id=args.task_id,
            repository_id=repository_id,
            source_path=args.source,
            destination=args.destination,
            branch=args.branch,
            base_ref=args.base_ref,
            owner=args.owner,
            remote=args.remote,
            head_owner=args.head_owner,
            head_repository=args.head_repository,
            base_branch=args.base_branch,
        )
    return result


def destination_show(core: Core, args, **_):
    row = bootstrap.get_destination(core.store, args.task_id)
    return {"destination": dict(row) if row is not None else None}


def fork_create(core: Core, args, *, gh: GhClient, **_):
    if args.dry_run:
        return forks.fork_repository(
            core,
            gh,
            task_id=args.task_id,
            identity=args.identity,
            lease=None,
            owner=args.upstream_owner,
            name=args.upstream_name,
            dry_run=True,
        )
    acquired = leases.acquire_work_leases(
        core.store, args.task_id, args.owner, 600
    )
    try:
        lease = next(
            lease.ref for lease in acquired
            if lease.resource == f"task:{args.task_id}"
        )
        return forks.fork_repository(
            core,
            gh,
            task_id=args.task_id,
            identity=args.identity,
            lease=lease,
            owner=args.upstream_owner,
            name=args.upstream_name,
            dry_run=False,
        )
    finally:
        for lease in acquired:
            try:
                leases.release(core.store, lease.ref)
            except Exception:
                pass


def worker_run(core: Core, args, *, runner: CommandRunner, **_):
    return worker.dispatch_task(
        core,
        runner,
        task_id=args.task_id,
        identity=args.identity,
        owner=args.owner,
        workspace_path=args.worktree,
        mode=args.mode,
        model=args.model,
        agent=args.agent,
        timeout=args.timeout,
        plan_id=args.plan,
        trusted_host=args.trusted_host,
        isolation_argv=args.isolation_command,
        resume_session_id=args.session,
        actor=args.identity,
    )


def worker_tick(core: Core, args, *, runner: CommandRunner, **_):
    return worker.tick_once(
        core,
        runner,
        identity=args.identity,
        owner=args.owner,
        mode=args.mode,
        model=args.model,
        agent=args.agent,
        timeout=args.timeout,
        trusted_host=args.trusted_host,
        isolation_argv=args.isolation_command,
    )


def worker_resume(core: Core, args, *, runner: CommandRunner, **_):
    lifecycle.resume_task(
        core.store, args.task_id, next_action="resume saved OpenCode session"
    )
    return worker.dispatch_task(
        core,
        runner,
        task_id=args.task_id,
        identity=args.identity,
        owner=args.owner,
        workspace_path=args.worktree,
        mode=args.mode,
        model=args.model,
        agent=args.agent,
        timeout=args.timeout,
        plan_id=args.plan,
        trusted_host=args.trusted_host,
        isolation_argv=args.isolation_command,
        resume_session_id=args.session,
        actor=args.identity,
    )


def worker_stop(core: Core, args, **_):
    return worker.terminate_active_attempt(
        core.store,
        args.task_id,
        reason=args.reason,
        confirmed_process_identity=args.confirm_process_identity,
    )


def commit_scoped(core: Core, args, *, runner: CommandRunner, **_):
    task_id = args.task_id
    if args.worktree:
        worktree = args.worktree
    else:
        from . import worktrees

        row = worktrees.latest_worktree(core.store, task_id, args.owner)
        if row is None:
            raise ValidationError(
                f"no registered worktree for task {task_id} and owner {args.owner!r}"
            )
        worktree = str(row["path"])
    paths = list(args.paths or []) + list(args.path_batch or [])
    if not paths:
        raise ValidationError(
            "commit requires --path FILE (repeatable) or --paths FILE ..."
        )
    acquired = leases.acquire_work_leases(core.store, task_id, args.owner, 600)
    try:
        task_lease = next(
            lease.ref for lease in acquired
            if lease.resource == f"task:{task_id}"
        )
        result = publish.commit_changes(
            core,
            runner,
            task_id=task_id,
            identity=args.identity,
            worktree_path=worktree,
            message=args.message,
            owner=args.owner,
            paths=paths,
            lease=task_lease,
        )
    finally:
        for lease in acquired:
            try:
                leases.release(core.store, lease.ref)
            except Exception:
                pass
    result["next_action"] = (
        "run fresh configured checks, record a fingerprint-bound review, "
        "then run deliver --dry-run"
    )
    return result


def check_classify(core: Core, args, **_):
    pairings.classify_check(
        core.store,
        args.check_id,
        classification=args.classification,
        rationale=args.rationale,
        source=args.source,
        actor=args.identity,
    )
    return {"check_id": args.check_id, "classification": args.classification}


def check_pair(core: Core, args, **_):
    pairing_id = pairings.pair_check_receipts(
        core.store,
        task_id=args.task_id,
        baseline_check_id=args.baseline,
        result_check_id=args.result,
        pairing_kind=args.kind,
        created_by=args.by,
        rationale=args.rationale,
        artifacts=core.artifacts,
        actor=args.by,
    )
    return {"pairing_id": pairing_id, "kind": args.kind}


def check_pair_list(core: Core, args, **_):
    return {"pairings": [dict(row) for row in pairings.list_pairings(core.store, args.task_id)]}


def check_show(core: Core, args, **_):
    row = core.store.one("SELECT * FROM checks WHERE id = ?", (args.check_id,))
    if row is None:
        raise ValidationError(f"check not found: {args.check_id}")
    result = dict(row)
    try:
        result["metadata"] = json.loads(result.pop("metadata_json") or "{}")
    except json.JSONDecodeError:
        result["metadata"] = {}
    return result
