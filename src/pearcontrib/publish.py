"""Publication broker: commits, pushes, PRs, and comments with durable gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import admission, bootstrap, operation_recovery, operations, worktrees
from .db import Store
from .errors import (
    AuthorizationError,
    PublicationBlocked,
    UnsupportedAction,
    ValidationError,
)
from .gitops import (
    capture_git_state,
    push_branch,
    remote_branch_sha,
    stage_and_commit,
)
from .github import GhClient
from .ids import canonical_json, payload_hash, sha256_text
from .leases import LeaseRef
from .plans import current_plan
from .publication import evaluate_publication_readiness
from .pull_requests import record_pull_request, update_pull_request_state
from .repositories import get_repository
from .subprocess_runner import CommandRunner
from .tasks import get_task, update_task
from .workspaces import record_workspace


def operation_marker(key: str) -> str:
    return f"<!-- pearcontrib-op: {key} -->"


def _require_certifiable_state(state) -> None:
    if state.truncated or not state.content_complete:
        raise PublicationBlocked(
            "workspace content could not be captured completely; refusing to "
            "certify or publish an incomplete checkpoint"
        )


# PR lifecycle identity is deliberately independent of mutable metadata and
# local commits. A revised title, body, plan, or HEAD is still the same
# contribution and must reuse its already-published PR.
CONTRIBUTION_GENERATION = 1


def _marker_present(body: str | None, marker: str) -> bool:
    return bool(body and marker in body)


def _pr_state(match: dict) -> str:
    value = str(match.get("state") or "open").lower()
    if value not in ("open", "closed", "merged"):
        raise PublicationBlocked(
            f"GitHub PR #{match.get('number')} has unrecognized state: {match.get('state')!r}"
        )
    return value


def contribution_pr_key(
    task_id: str,
    *,
    head_owner: str,
    head_repository: str,
    branch: str,
    base: str,
) -> str:
    """Stable key for the task's explicit contribution generation and target."""
    return "pr:" + sha256_text(
        canonical_json(
            {
                "task": task_id,
                "contribution_generation": CONTRIBUTION_GENERATION,
                "head_owner": head_owner,
                "head_repository": head_repository,
                "branch": branch,
                "base": base,
            }
        )
    )


def _target_mismatches(
    match: dict,
    *,
    head_owner: str,
    head_repository: str,
    branch: str,
    base: str,
) -> list[str]:
    """Return every way a remote PR differs from the exact contribution target."""
    problems: list[str] = []
    owner = (match.get("headRepositoryOwner") or {}).get("login")
    repository = (match.get("headRepository") or {}).get("name")
    if owner != head_owner:
        problems.append(f"head owner {owner!r} != {head_owner!r}")
    if repository != head_repository:
        problems.append(f"head repository {repository!r} != {head_repository!r}")
    if match.get("headRefName") != branch:
        problems.append(f"head branch {match.get('headRefName')!r} != {branch!r}")
    if match.get("baseRefName") != base:
        problems.append(f"base branch {match.get('baseRefName')!r} != {base!r}")
    return problems


def _remote_branch_prs(gh: GhClient, owner: str, name: str, branch: str) -> list[dict]:
    found = gh.find_pr_by_head(owner, name, branch, any_owner=True)
    if not found["complete"]:
        raise PublicationBlocked(
            "PR reconciliation is incomplete; refusing to create a duplicate"
        )
    return list(found["matches"])


def _operation_marker(operation) -> str:
    return operation_marker(str(operation["idempotency_key"]))


def _known_task_pr_numbers(store: Store, task_id: str, repository_id: str) -> set[int]:
    rows = store.all(
        "SELECT number FROM pull_requests WHERE task_id = ? AND repository_id = ?",
        (task_id, repository_id),
    )
    return {int(row["number"]) for row in rows}


def _receipt(match: dict, marker: str, *, reconciled: bool) -> dict:
    return {
        "number": match.get("number"),
        "url": match.get("url"),
        "head_sha": match.get("headRefOid"),
        "reconciled": reconciled,
        "marker": marker,
    }


def _reconcile_unknown_operations(
    core,
    *,
    operations_to_reconcile: list,
    match: dict,
    marker_for_operation,
    identity: str,
    repository_id: str,
    task_id: str,
    base: str,
) -> None:
    for operation in operations_to_reconcile:
        if operation["state"] != "unknown":
            continue
        operation_marker_value = marker_for_operation(operation)
        receipt = _receipt(match, operation_marker_value, reconciled=True)
        _record_pr(
            core.store,
            task_id,
            repository_id,
            match,
            match.get("headRefOid"),
            base,
        )
        operation_recovery.reconcile_operation(
            core.store,
            core.authorizer,
            str(operation["id"]),
            identity=identity,
            receipt=receipt,
            resolution="existing PR matched contribution operation marker",
            actor="publication-broker",
        )


def _record_pr(store: Store, task_id: str, repository_id: str, match: dict, head_sha: str | None, base: str) -> str:
    number = match.get("number")
    if not number:
        raise PublicationBlocked("GitHub PR match has no number")
    existing = store.one(
        "SELECT * FROM pull_requests WHERE repository_id = ? AND number = ?",
        (repository_id, int(number)),
    )
    state = _pr_state(match)
    if existing is not None:
        update_pull_request_state(
            store, str(existing["id"]), state=state,
            head_sha=head_sha, draft=bool(match.get("isDraft")),
            actor="publication-broker",
        )
        return str(existing["id"])
    return record_pull_request(
        store,
        task_id=task_id,
        number=int(number),
        url=match.get("url"),
        state=state,
        head_sha=head_sha,
        base_branch=base,
        draft=bool(match.get("isDraft")),
        actor="publication-broker",
    )


def _reconcile_create_pr(
    core,
    gh: GhClient,
    operation_id: str,
    *,
    identity: str,
    owner: str,
    name: str,
    branch: str,
    base: str,
    head_owner: str | None,
    repository_id: str,
    task_id: str,
) -> dict | None:
    operation = operations.get_operation(core.store, operation_id)
    marker = _operation_marker(operation)
    expected_owner = head_owner or owner
    matches = []
    for match in _remote_branch_prs(gh, owner, name, branch):
        if not _marker_present(match.get("body"), marker):
            continue
        problems = _target_mismatches(
            match,
            head_owner=expected_owner,
            head_repository=name,
            branch=branch,
            base=base,
        )
        if problems:
            raise PublicationBlocked(
                f"operation marker was found on PR #{match.get('number')} with a "
                f"different target: {', '.join(problems)}"
            )
        matches.append(match)
    if len(matches) > 1:
        raise PublicationBlocked("multiple PRs carry the same operation marker")
    if not matches:
        return None
    match = matches[0]
    state = _pr_state(match)
    if state != "open":
        raise PublicationBlocked(
            f"matching PR #{match.get('number')} is {state}; a new contribution "
            "generation must be explicitly recorded instead of replacing it"
        )
    receipt = _receipt(match, marker, reconciled=True)
    _record_pr(core.store, task_id, repository_id, match, match.get("headRefOid"), base)
    operation_recovery.reconcile_operation(
        core.store,
        core.authorizer,
        operation_id,
        identity=identity,
        receipt=receipt,
        resolution="existing PR matched stable operation marker",
        actor="publication-broker",
    )
    return receipt


def _current_login_or_block(gh: GhClient, identity: str) -> str:
    current = gh.current_login()
    if current != identity:
        raise AuthorizationError(
            f"remote identity changed: operation was prepared for {identity!r}, "
            f"gh is authenticated as {current!r}"
        )
    return current


def _destination_target_problems(
    destination,
    repository,
    *,
    remote: str,
    branch: str,
    base: str,
    repo_owner: str,
    head_owner: str | None,
) -> list[str]:
    """Compare every requested publication coordinate with the record."""
    problems: list[str] = []
    if str(remote) != str(destination["remote"]):
        problems.append(
            f"remote {remote!r} != recorded {destination['remote']!r}"
        )
    if str(branch) != str(destination["branch"]):
        problems.append(
            f"branch {branch!r} != recorded {destination['branch']!r}"
        )
    recorded_base = destination["base_branch"]
    if recorded_base is not None and str(base) != str(recorded_base):
        problems.append(f"base {base!r} != recorded {recorded_base!r}")
    registered_owner = str(repository["owner"])
    if str(repo_owner).casefold() != registered_owner.casefold():
        problems.append(
            f"repository owner {repo_owner!r} != registered {registered_owner!r}"
        )
    recorded_head_repository = destination["head_repository"]
    registered_name = str(repository["name"])
    if (
        recorded_head_repository is not None
        and str(recorded_head_repository).casefold() != registered_name.casefold()
    ):
        problems.append(
            f"head repository {recorded_head_repository!r} != registered "
            f"{registered_name!r}"
        )
    recorded_head_owner = destination["head_owner"] or registered_owner
    requested_head_owner = head_owner or repo_owner
    if str(requested_head_owner).casefold() != str(recorded_head_owner).casefold():
        problems.append(
            f"head owner {requested_head_owner!r} != recorded {recorded_head_owner!r}"
        )
    return problems


def _require_grant(core, *, identity: str, action: str, repository_id: str, task_id: str, plan_id: str | None, fingerprint: str, target: str):
    return core.authorizer.require(
        identity=identity,
        action=action,
        repository_id=repository_id,
        task_id=task_id,
        plan_id=plan_id,
        subject_fingerprint=fingerprint,
        target={"target": target},
    )


def commit_changes(
    core,
    runner: CommandRunner,
    *,
    task_id: str,
    identity: str,
    worktree_path: str | Path,
    message: str,
    owner: str,
    paths: list[str] | None = None,
    lease: LeaseRef | None = None,
) -> dict:
    store = core.store
    if lease is None:
        raise ValidationError("commit requires a task lease")
    if not paths:
        raise ValidationError(
            "commit requires explicit file paths; all-path staging is prohibited"
        )
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    worktrees.assert_worktree_owned(
        store, task_id=task_id, repository_id=str(repository["id"]),
        path=worktree_path, owner=owner,
    )
    if bootstrap.get_destination(store, task_id) is not None:
        bootstrap.attest_destination(
            store, runner, task_id=task_id, workspace_path=str(worktree_path)
        )
    with store.tx(immediate=True):
        admission.admit_work(store, lease, task_id)
    state = capture_git_state(runner, worktree_path)
    _require_certifiable_state(state)
    plan = current_plan(store, task_id)
    plan_id = str(plan["id"]) if plan else None
    _require_grant(
        core,
        identity=identity,
        action="commit",
        repository_id=str(repository["id"]),
        task_id=task_id,
        plan_id=plan_id,
        fingerprint=state.fingerprint,
        target=state.root,
    )
    sha = stage_and_commit(runner, worktree_path, message, paths=paths)
    after = capture_git_state(runner, worktree_path)
    _require_certifiable_state(after)
    record_workspace(
        store,
        task_id=task_id,
        path=after.root,
        base_sha=after.base_sha,
        head_sha=after.head_sha or "UNBORN",
        untracked_fingerprint=after.untracked_fingerprint,
        environment_fingerprint=after.environment_fingerprint,
        tracked_diff_hash=after.tracked_diff_hash,
        index_diff_hash=after.index_diff_hash,
        base_ref=after.branch,
        dirty=after.dirty,
        content_complete=after.content_complete,
        actor=identity,
    )
    return {"commit": sha, "fingerprint": after.fingerprint, "worktree": after.root}


def publish(
    core,
    gh: GhClient,
    runner: CommandRunner,
    *,
    task_id: str,
    identity: str,
    worktree_path: str | Path,
    owner: str,
    branch: str,
    base: str,
    title: str,
    body: str,
    lease: LeaseRef | None = None,
    plan_id: str | None = None,
    remote: str = "origin",
    repo_owner: str | None = None,
    head_owner: str | None = None,
    push: bool = True,
    create_pr: bool = True,
    commit: bool = False,
    commit_message: str | None = None,
    paths: list[str] | None = None,
    expected_remote_sha: str | None = None,
    draft: bool = False,
    dry_run: bool = False,
) -> dict:
    """Run publication steps in order; each write is separately authorized."""
    store = core.store
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    repo_owner_value = repo_owner or str(repository["owner"])
    worktrees.assert_worktree_owned(
        store,
        task_id=task_id,
        repository_id=str(repository["id"]),
        path=worktree_path,
        owner=owner,
    )
    destination = bootstrap.get_destination(store, task_id)
    destination_attestation = None
    destination_attestation_problem = None
    if destination is not None:
        try:
            destination_attestation = bootstrap.attest_destination(
                store, runner, task_id=task_id, workspace_path=str(worktree_path)
            )
        except ValidationError as exc:
            if not dry_run:
                raise
            destination_attestation_problem = str(exc)
        # An omitted head owner inherits the recorded destination rather than
        # silently defaulting back to the upstream owner.
        if head_owner is None and destination["head_owner"] is not None:
            head_owner = str(destination["head_owner"])
    state = capture_git_state(runner, worktree_path)
    target_problems = (
        _destination_target_problems(
            destination,
            repository,
            remote=str(remote),
            branch=str(branch),
            base=str(base),
            repo_owner=str(repo_owner_value),
            head_owner=head_owner,
        )
        if destination is not None
        else []
    )
    if target_problems and dry_run:
        return {
            "dry_run": True,
            "ready": False,
            "blockers": [
                f"destination_target_mismatch:{problem}" for problem in target_problems
            ],
            "fingerprint": state.fingerprint,
            "worktree": state.as_dict(),
            "branch": branch,
            "dirty": state.dirty,
            "remote_effect": False,
        }
    if target_problems:
        raise PublicationBlocked(
            "publication target does not match the recorded destination: "
            + "; ".join(target_problems)
        )
    push_resolution = None
    push_problem = None
    if push:
        try:
            push_resolution = bootstrap.validate_push_destination(
                store,
                runner,
                task_id=task_id,
                workspace_path=str(worktree_path),
                remote=str(remote),
                head_owner=head_owner or repo_owner_value,
                head_repository=str(repository["name"]),
            )
        except ValidationError as exc:
            push_problem = str(exc)
        if (
            create_pr
            and push_resolution is not None
            and push_resolution.get("local_only")
        ):
            push_problem = (
                "a local-only push target cannot be evidence for a GitHub "
                "pull request"
            )
    if dry_run:
        if destination_attestation_problem is not None:
            prefix = (
                "push_destination_invalid"
                if "push" in destination_attestation_problem.lower()
                else "destination_attestation_invalid"
            )
            return {
                "dry_run": True,
                "ready": False,
                "blockers": [f"{prefix}:{destination_attestation_problem}"],
                "fingerprint": state.fingerprint,
                "worktree": state.as_dict(),
                "branch": branch,
                "dirty": state.dirty,
                "remote_effect": False,
            }
        if (
            create_pr
            and destination_attestation is not None
            and destination_attestation.get("local_only")
        ):
            return {
                "dry_run": True,
                "ready": False,
                "blockers": [
                    "destination_attestation_invalid:a local-only destination "
                    "cannot back a GitHub pull request"
                ],
                "fingerprint": state.fingerprint,
                "worktree": state.as_dict(),
                "branch": branch,
                "dirty": state.dirty,
                "remote_effect": False,
            }
        if push_problem is not None:
            return {
                "dry_run": True,
                "ready": False,
                "blockers": [f"push_destination_invalid:{push_problem}"],
                "fingerprint": state.fingerprint,
                "worktree": state.as_dict(),
                "branch": branch,
                "dirty": state.dirty,
                "remote_effect": False,
            }
        if state.truncated or not state.content_complete:
            blockers = ["workspace_content_incomplete"]
        else:
            plan = current_plan(store, task_id)
            readiness = evaluate_publication_readiness(
                store,
                core.authorizer,
                task_id=task_id,
                identity=identity,
                fingerprint=state.fingerprint,
                action="create_pr" if create_pr else "push",
                target={"target": f"{repo_owner_value}/{repository['name']}@{branch}->{base}"},
            )
            blockers = readiness.blockers
        return {
            "dry_run": True,
            "ready": not blockers,
            "blockers": blockers,
            "fingerprint": state.fingerprint,
            "worktree": state.as_dict(),
            "branch": branch,
            "dirty": state.dirty,
            "remote_effect": False,
        }
    if push_problem is not None:
        raise PublicationBlocked(
            f"push destination is not valid: {push_problem}"
        )
    if (
        create_pr
        and destination_attestation is not None
        and destination_attestation.get("local_only")
    ):
        raise PublicationBlocked(
            "a local-only destination cannot be evidence for a GitHub pull request"
        )
    _require_certifiable_state(state)
    if lease is None:
        raise ValidationError("publication requires a task lease")
    if commit and not commit_message:
        raise ValidationError("commit_message is required when commit=True")
    if commit and not paths:
        raise ValidationError(
            "commit=True requires explicit paths; all-path staging is prohibited"
        )
    current_login = _current_login_or_block(gh, identity)
    plan = current_plan(store, task_id) if plan_id is None else store.one(
        "SELECT * FROM plans WHERE id = ?", (plan_id,)
    )
    plan_id_value = str(plan["id"]) if plan is not None else None
    if commit:
        if not commit_message:
            raise ValidationError("commit_message is required when commit=True")
        if not paths:
            raise ValidationError(
                "commit=True requires explicit paths; all-path staging is prohibited"
            )
        commit_changes(
            core, runner, task_id=task_id, identity=identity,
            worktree_path=worktree_path, message=commit_message, owner=owner,
            lease=lease, paths=paths,
        )
        state = capture_git_state(runner, worktree_path)
        _require_certifiable_state(state)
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
        actor=identity,
    )
    if state.dirty:
        raise PublicationBlocked(
            "worktree is dirty; commit explicitly and rerun checks against the committed HEAD"
        )
    action = "create_pr" if create_pr else "push"
    readiness = evaluate_publication_readiness(
        store,
        core.authorizer,
        task_id=task_id,
        identity=identity,
        fingerprint=state.fingerprint,
        action=action,
        target={"target": f"{repo_owner_value}/{repository['name']}@{branch}->{base}"},
    )
    if not readiness.ready:
        raise PublicationBlocked("publication blocked: " + ", ".join(readiness.blockers))
    result: dict[str, Any] = {
        "dry_run": False,
        "identity": current_login,
        "fingerprint": state.fingerprint,
        "head_sha": state.head_sha,
        "pushed": False,
        "pull_request": None,
    }
    if push:
        if push_resolution is None or push_resolution["push_url"] is None:
            raise PublicationBlocked(
                "push destination could not be validated to a concrete URL"
            )
        # Bind every read and write in this push to Git's validated effective
        # destination, not to a remote alias that could be reconfigured.
        push_remote = str(push_resolution["push_url"])
        bootstrap.require_stable_push_url(
            runner, workspace_path=str(worktree_path), push_url=push_remote
        )
        observed = remote_branch_sha(runner, worktree_path, push_remote, branch)
        expected = expected_remote_sha if expected_remote_sha is not None else observed
        push_target = f"{push_remote}:{branch}"
        push_payload = {
            "remote": remote,
            "push_url": push_remote,
            "branch": branch,
            "expected_remote_sha": expected,
            "head_sha": state.head_sha,
            "allow_create": observed is None,
        }
        push_key = "push:" + sha256_text(canonical_json({
            "task": task_id, "plan": plan_id_value, "fingerprint": state.fingerprint,
            "target": push_target, "payload": push_payload,
        }))
        operation_id = operations.prepare_operation(
            store, core.authorizer, identity=identity, task_id=task_id,
            action="push", target=push_target, payload=push_payload,
            idempotency_key=push_key, lease=lease, plan_id=plan_id_value,
            subject_fingerprint=state.fingerprint, actor="publication-broker",
        )
        operation = operations.get_operation(store, operation_id)
        if operation["state"] in ("succeeded", "reconciled"):
            result["pushed"] = True
        else:
            if operation["state"] == "unknown":
                bootstrap.require_stable_push_url(
                    runner, workspace_path=str(worktree_path), push_url=push_remote
                )
                current_remote = remote_branch_sha(
                    runner, worktree_path, push_remote, branch
                )
                if current_remote != state.head_sha:
                    raise PublicationBlocked(
                        "push outcome unknown and remote tip cannot be reconciled to HEAD"
                    )
                operation_recovery.reconcile_operation(
                    store, core.authorizer, operation_id, identity=identity,
                    receipt={"remote_sha": current_remote, "verified": True},
                    resolution="remote branch matches local HEAD", actor="publication-broker",
                )
            else:
                operations.start_operation(
                    store, core.authorizer, operation_id, identity=identity,
                    lease=lease, actor="publication-broker",
                )
                try:
                    bootstrap.require_stable_push_url(
                        runner, workspace_path=str(worktree_path),
                        push_url=push_remote,
                    )
                except ValidationError as exc:
                    operations.fail_operation(
                        store, operation_id, lease=lease, error=str(exc),
                        actor="publication-broker",
                    )
                    raise PublicationBlocked(
                        f"push destination changed before transport: {exc}"
                    ) from exc
                try:
                    pushed_sha = push_branch(
                        runner, worktree_path, remote=push_remote, branch=branch,
                        expected_remote_sha=expected, allow_create=observed is None,
                    )
                except Exception as exc:
                    if "timed out" in str(exc).lower():
                        operation_recovery.mark_operation_unknown(
                            store, operation_id, f"push timed out: {exc}",
                            actor="publication-broker",
                        )
                        raise PublicationBlocked(
                            "push timed out; remote state must be reconciled before retry"
                        ) from exc
                    operations.fail_operation(
                        store, operation_id, lease=lease, error=str(exc),
                        actor="publication-broker",
                    )
                    raise
                try:
                    bootstrap.require_stable_push_url(
                        runner, workspace_path=str(worktree_path),
                        push_url=push_remote,
                    )
                except ValidationError as exc:
                    operation_recovery.mark_operation_unknown(
                        store,
                        operation_id,
                        f"push URL resolution changed after push: {exc}",
                        actor="publication-broker",
                    )
                    raise PublicationBlocked(
                        "push URL resolution changed after the push; remote effect "
                        "must be reconciled before retry"
                    ) from exc
                operations.complete_operation(
                    store, core.authorizer, operation_id, identity=identity,
                    lease=lease, receipt={"remote_sha": pushed_sha},
                    actor="publication-broker",
                )
            result["pushed"] = True
        result["push_url"] = push_remote
        result["push_local_only"] = bool(push_resolution["local_only"])

    if create_pr:
        repository_name = str(repository["name"])
        repository_id = str(repository["id"])
        expected_head_owner = head_owner or repo_owner_value
        pr_target = f"{repo_owner_value}/{repository_name}@{branch}->{base}"
        key = contribution_pr_key(
            task_id,
            head_owner=expected_head_owner,
            head_repository=repository_name,
            branch=branch,
            base=base,
        )
        marker = operation_marker(key)
        body_with_marker = body.rstrip() + "\n\n" + marker + "\n"
        body_digest = payload_hash(body_with_marker)
        payload = {
            "title": title,
            "base": base,
            "branch": branch,
            "body_hash": body_digest,
            "draft": bool(draft),
        }
        current_payload_hash = payload_hash(payload)

        prior_operations = store.all(
            "SELECT * FROM operations WHERE task_id = ? AND action = 'create_pr' "
            "ORDER BY prepared_at, rowid",
            (task_id,),
        )
        stable_operations = [
            item for item in prior_operations if item["idempotency_key"] == key
        ]
        known_numbers = _known_task_pr_numbers(store, task_id, repository_id)
        remote_prs = _remote_branch_prs(gh, repo_owner_value, repository_name, branch)
        operation_markers = {
            str(item["id"]): _operation_marker(item) for item in prior_operations
        }

        exact_matches: list[dict] = []
        for match in remote_prs:
            problems = _target_mismatches(
                match,
                head_owner=expected_head_owner,
                head_repository=repository_name,
                branch=branch,
                base=base,
            )
            marker_hit = any(
                _marker_present(match.get("body"), marker_value)
                for marker_value in operation_markers.values()
            )
            known_match = int(match.get("number") or 0) in known_numbers
            if problems:
                if marker_hit or known_match:
                    raise PublicationBlocked(
                        f"existing PR #{match.get('number')} belongs to this task but "
                        f"does not match the exact contribution target: "
                        f"{', '.join(problems)}"
                    )
                continue
            exact_matches.append(match)
        if len(exact_matches) > 1:
            raise PublicationBlocked(
                "multiple PRs match the same contribution target; reconcile before reuse"
            )
        existing_pr = exact_matches[0] if exact_matches else None

        if existing_pr is not None:
            number = int(existing_pr.get("number") or 0)
            state_value = _pr_state(existing_pr)
            marker_hit = any(
                _marker_present(existing_pr.get("body"), marker_value)
                for marker_value in operation_markers.values()
            )
            if state_value != "open":
                raise PublicationBlocked(
                    f"PR #{number} is {state_value}; refusing to reopen or replace it "
                    "without an explicitly recorded new contribution generation"
                )
            if not marker_hit and number not in known_numbers:
                raise PublicationBlocked(
                    f"PR #{number} is on the exact target but is not associated with "
                    "this contribution; reconcile it instead of creating a duplicate"
                )
            matching_unknown = [
                item
                for item in prior_operations
                if item["state"] == "unknown"
                and _marker_present(
                    existing_pr.get("body"), _operation_marker(item)
                )
            ]
            _reconcile_unknown_operations(
                core,
                operations_to_reconcile=matching_unknown,
                match=existing_pr,
                marker_for_operation=_operation_marker,
                identity=identity,
                repository_id=repository_id,
                task_id=task_id,
                base=base,
            )
            stable_operations = [
                operations.get_operation(store, str(item["id"]))
                for item in stable_operations
            ]
            unmatched_unknown = [
                item
                for item in prior_operations
                if item["state"] == "unknown" and item not in matching_unknown
            ]
            if unmatched_unknown:
                raise PublicationBlocked(
                    "a prior PR create operation for this contribution remains unknown "
                    "without a matching PR; reconcile it before reuse"
                )
            stable_operation = stable_operations[0] if stable_operations else None
            if stable_operation is not None and stable_operation["state"] == "running":
                raise PublicationBlocked(
                    "a prior PR create operation is still running; reconcile it before reuse"
                )
            if stable_operation is not None and stable_operation["state"] in (
                "succeeded",
                "reconciled",
            ):
                receipt = json.loads(stable_operation["receipt_json"] or "{}")
                receipt.setdefault("number", number)
                receipt.setdefault("url", existing_pr.get("url"))
                receipt.setdefault("head_sha", existing_pr.get("headRefOid"))
                result["pull_request"] = receipt
            else:
                if stable_operation is not None and stable_operation[
                    "payload_hash"
                ] != current_payload_hash:
                    raise PublicationBlocked(
                        "a prior PR create operation for this contribution used "
                        "different metadata and no update action is authorized; "
                        "reconcile instead of creating another PR"
                    )
                if stable_operation is None:
                    operation_id = operations.prepare_operation(
                        store,
                        core.authorizer,
                        identity=identity,
                        task_id=task_id,
                        action="create_pr",
                        target=pr_target,
                        payload=payload,
                        idempotency_key=key,
                        lease=lease,
                        plan_id=plan_id_value,
                        subject_fingerprint=state.fingerprint,
                        actor="publication-broker",
                    )
                else:
                    operation_id = str(stable_operation["id"])
                operations.start_operation(
                    store,
                    core.authorizer,
                    operation_id,
                    identity=identity,
                    lease=lease,
                    actor="publication-broker",
                )
                _record_pr(
                    store,
                    task_id,
                    repository_id,
                    existing_pr,
                    existing_pr.get("headRefOid"),
                    base,
                )
                receipt = _receipt(existing_pr, marker, reconciled=True)
                operations.complete_operation(
                    store,
                    core.authorizer,
                    operation_id,
                    identity=identity,
                    lease=lease,
                    receipt=receipt,
                    actor="publication-broker",
                )
                result["pull_request"] = receipt
                stable_operation = operations.get_operation(store, operation_id)
            prior_payload = (
                json.loads(stable_operation["payload_json"] or "{}")
                if stable_operation is not None
                else {}
            )
            update_needed = []
            if prior_payload.get("title") != title:
                update_needed.append("title")
            if prior_payload.get("body_hash") != body_digest:
                update_needed.append("body")
            if update_needed:
                result["pull_request"]["update_needed"] = update_needed
        else:
            if known_numbers:
                raise PublicationBlocked(
                    "this task already tracks PR(s) that do not match the exact "
                    "contribution target; reconcile instead of creating another PR"
                )
            unresolved = [
                item
                for item in prior_operations
                if item["state"] in ("unknown", "running")
            ]
            if unresolved:
                raise PublicationBlocked(
                    "a prior PR create operation for this contribution is unresolved "
                    "and no matching PR was found; reconcile before reissuing"
                )
            terminal = [
                item
                for item in prior_operations
                if item["state"] in ("succeeded", "reconciled")
            ]
            if terminal:
                raise PublicationBlocked(
                    "a prior PR create operation recorded success but its exact PR "
                    "could not be found; reconcile instead of creating another PR"
                )
            stable_operation = stable_operations[0] if stable_operations else None
            if stable_operation is not None:
                if stable_operation["payload_hash"] != current_payload_hash:
                    raise PublicationBlocked(
                        "PR create idempotency payload conflict for this contribution; "
                        "refusing to create another PR"
                    )
                if stable_operation["state"] not in ("prepared", "failed"):
                    raise PublicationBlocked(
                        f"PR create operation is in state {stable_operation['state']}; "
                        "reconcile before retrying"
                    )
                operation_id = str(stable_operation["id"])
            else:
                operation_id = operations.prepare_operation(
                    store,
                    core.authorizer,
                    identity=identity,
                    task_id=task_id,
                    action="create_pr",
                    target=pr_target,
                    payload=payload,
                    idempotency_key=key,
                    lease=lease,
                    plan_id=plan_id_value,
                    subject_fingerprint=state.fingerprint,
                    actor="publication-broker",
                )
            operations.start_operation(
                store,
                core.authorizer,
                operation_id,
                identity=identity,
                lease=lease,
                actor="publication-broker",
            )
            try:
                created = gh.create_pull_request(
                    owner=repo_owner_value,
                    name=repository_name,
                    head=(
                        f"{head_owner}:{branch}"
                        if head_owner and head_owner != repo_owner_value
                        else branch
                    ),
                    base=base,
                    title=title,
                    body=body_with_marker,
                    cwd=state.root,
                    draft=draft,
                )
            except Exception as exc:
                operation_recovery.mark_operation_unknown(
                    store,
                    operation_id,
                    f"PR create result unknown: {exc}",
                    actor="publication-broker",
                )
                reconciled = _reconcile_create_pr(
                    core,
                    gh,
                    operation_id,
                    identity=identity,
                    owner=repo_owner_value,
                    name=repository_name,
                    branch=branch,
                    base=base,
                    head_owner=head_owner,
                    repository_id=repository_id,
                    task_id=task_id,
                )
                if reconciled is None:
                    raise PublicationBlocked(
                        "PR creation outcome unknown and could not be reconciled; "
                        "refusing to reissue"
                    ) from exc
                result["pull_request"] = reconciled
            else:
                matches: list[dict] = []
                for match in _remote_branch_prs(
                    gh, repo_owner_value, repository_name, branch
                ):
                    if not _marker_present(match.get("body"), marker):
                        continue
                    problems = _target_mismatches(
                        match,
                        head_owner=expected_head_owner,
                        head_repository=repository_name,
                        branch=branch,
                        base=base,
                    )
                    if problems:
                        operation_recovery.mark_operation_unknown(
                            store,
                            operation_id,
                            "created PR marker appeared on a different target: "
                            + ", ".join(problems),
                            actor="publication-broker",
                        )
                        raise PublicationBlocked(
                            "created PR marker matched a PR with a different target; "
                            "remote result remains unknown"
                        )
                    matches.append(match)
                if len(matches) != 1:
                    operation_recovery.mark_operation_unknown(
                        store,
                        operation_id,
                        "PR created but cannot be found exactly once by marker yet",
                        actor="publication-broker",
                    )
                    raise PublicationBlocked(
                        "PR creation returned but reconciliation did not find exactly "
                        "one matching PR; remote result remains unknown"
                    )
                match = matches[0]
                if _pr_state(match) != "open":
                    operation_recovery.mark_operation_unknown(
                        store,
                        operation_id,
                        "created PR is not open at reconciliation time",
                        actor="publication-broker",
                    )
                    raise PublicationBlocked(
                        "PR creation returned but the PR is not open; reconcile before retry"
                    )
                receipt = _receipt(match, marker, reconciled=False)
                receipt["url"] = receipt.get("url") or created.get("url")
                _record_pr(
                    store, task_id, repository_id, match, state.head_sha, base
                )
                operations.complete_operation(
                    store,
                    core.authorizer,
                    operation_id,
                    identity=identity,
                    lease=lease,
                    receipt=receipt,
                    actor="publication-broker",
                )
                result["pull_request"] = receipt
    result["draft"] = bool(draft)
    if result.get("pull_request") and not dry_run:
        current_task = get_task(store, task_id)
        if current_task["stage"] in ("verifying", "publishing", "follow_up"):
            update_task(
                store,
                task_id,
                stage="follow_up",
                execution_status="waiting",
                waiting_reason="PR submitted; CI and review must be synced on demand",
                next_action="sync PR checks/reviews and address any requested changes",
                blocked_reason=None,
                lease=lease,
                actor="publication-broker",
            )
    return result


def comment_on_pr(
    core,
    gh: GhClient,
    *,
    task_id: str,
    identity: str,
    lease: LeaseRef,
    pr_number: int,
    body: str,
    plan_id: str | None = None,
    fingerprint: str | None = None,
    dry_run: bool = False,
) -> dict:
    store = core.store
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    if dry_run:
        return {"dry_run": True, "remote_effect": False, "pr_number": pr_number}
    _current_login_or_block(gh, identity)
    key = "comment:" + sha256_text(canonical_json({
        "task": task_id, "pr": pr_number, "body": body, "plan": plan_id,
        "fingerprint": fingerprint,
    }))
    marker = operation_marker(key)
    body_with_marker = body.rstrip() + "\n\n" + marker + "\n"
    target = f"{repository['owner']}/{repository['name']}#{pr_number}"
    operation_id = operations.prepare_operation(
        store, core.authorizer, identity=identity, task_id=task_id,
        action="comment", target=target,
        payload={"pr": pr_number, "body_hash": payload_hash(body_with_marker)},
        idempotency_key=key, lease=lease, plan_id=plan_id,
        subject_fingerprint=fingerprint, actor="publication-broker",
    )
    operation = operations.get_operation(store, operation_id)
    if operation["state"] in ("succeeded", "reconciled"):
        return json.loads(operation["receipt_json"] or "{}")
    if operation["state"] == "unknown":
        comments = gh.pr_comments(
            str(repository["owner"]), str(repository["name"]), pr_number
        )
        if comments.complete:
            matched = [
                item for item in comments.items if marker in str(item.get("body") or "")
            ]
            if len(matched) == 1:
                receipt = {
                    "comment_id": matched[0].get("id"),
                    "reconciled": True,
                    "marker": marker,
                }
                operation_recovery.reconcile_operation(
                    store,
                    core.authorizer,
                    operation_id,
                    identity=identity,
                    receipt=receipt,
                    resolution="comment marker found after unknown result",
                    actor="publication-broker",
                )
                return receipt
        raise PublicationBlocked(
            "comment outcome unknown; reconcile comments before retrying"
        )
    comments = gh.pr_comments(
        str(repository["owner"]), str(repository["name"]), pr_number
    )
    if not comments.complete:
        raise PublicationBlocked("comment pagination is incomplete; refusing duplicate risk")
    existing = [
        item for item in comments.items if marker in str(item.get("body") or "")
    ]
    operations.start_operation(
        store, core.authorizer, operation_id, identity=identity, lease=lease,
        actor="publication-broker",
    )
    if existing:
        receipt = {"comment_id": existing[0].get("id"), "reconciled": True, "marker": marker}
    else:
        try:
            gh.comment_on_pr(
                owner=str(repository["owner"]), name=str(repository["name"]),
                number=pr_number, body=body_with_marker,
            )
        except Exception as exc:
            operation_recovery.mark_operation_unknown(
                store, operation_id, f"comment result unknown: {exc}",
                actor="publication-broker",
            )
            comments = gh.pr_comments(
                str(repository["owner"]), str(repository["name"]), pr_number
            )
            matched = [
                item for item in comments.items if marker in str(item.get("body") or "")
            ] if comments.complete else []
            if len(matched) == 1:
                receipt = {
                    "comment_id": matched[0].get("id"),
                    "reconciled": True,
                    "marker": marker,
                }
                operation_recovery.reconcile_operation(
                    store,
                    core.authorizer,
                    operation_id,
                    identity=identity,
                    receipt=receipt,
                    resolution="comment marker found after unknown result",
                    actor="publication-broker",
                )
                return receipt
            raise PublicationBlocked(
                "comment outcome unknown; reconcile before retrying"
            ) from exc
        receipt = {"comment_id": None, "reconciled": False, "marker": marker}
    operations.complete_operation(
        store, core.authorizer, operation_id, identity=identity, lease=lease,
        receipt=receipt, actor="publication-broker",
    )
    return receipt


def unsupported(action: str) -> None:
    raise UnsupportedAction(
        f"{action} is intentionally unsupported; PearContrib never performs "
        "merge, force-push, or destructive remote operations"
    )
