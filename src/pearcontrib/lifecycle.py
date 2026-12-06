"""High-level discovery, triage, investigation, status, and resume helpers."""

from __future__ import annotations

import json
from . import evidence, leases, plans, reviews, snapshots, tasks
from .db import Store
from .errors import ConflictError, ValidationError
from .events import record_event
from .github import GhClient
from .repositories import (
    assess_candidate,
    candidate_is_ready,
    create_candidate,
    create_repository,
    find_repository,
    get_candidate,
    get_repository,
    update_repository,
)
from .tasks import create_task, get_task, update_task
from .workspaces import latest_workspace


def _repo_coordinates(metadata: dict) -> tuple[str, str, str, str | None]:
    github_id = metadata.get("id")
    if github_id is None:
        raise ValidationError("GitHub repository metadata has no stable id")
    full = metadata.get("nameWithOwner") or ""
    owner = (metadata.get("owner") or {}).get("login")
    name = metadata.get("name") or (full.split("/", 1)[1] if "/" in full else None)
    if not owner or not name:
        if "/" not in full:
            raise ValidationError("GitHub repository metadata has no owner/name")
        owner, name = full.split("/", 1)
    default_ref = (metadata.get("defaultBranchRef") or {}).get("name")
    return str(github_id), str(owner), str(name), default_ref


def upsert_github_repository(store: Store, gh: GhClient, owner: str, name: str) -> str:
    metadata = gh.repo_metadata(owner, name)
    github_id, resolved_owner, resolved_name, default_ref = _repo_coordinates(metadata)
    existing = store.one(
        "SELECT * FROM repositories WHERE provider = 'github' AND github_id = ?",
        (github_id,),
    )
    if existing is not None:
        if (
            existing["owner"] != resolved_owner
            or existing["name"] != resolved_name
            or existing["default_branch"] != default_ref
        ):
            update_repository(
                store,
                str(existing["id"]),
                owner=resolved_owner,
                name=resolved_name,
                default_branch=default_ref,
                metadata=metadata,
            )
        return str(existing["id"])
    by_name = find_repository(store, "github", resolved_owner, resolved_name)
    if by_name is not None:
        if by_name["github_id"] not in (None, github_id):
            raise ConflictError(
                f"{resolved_owner}/{resolved_name} already has a different GitHub id"
            )
        update_repository(
            store, str(by_name["id"]), github_id=github_id, default_branch=default_ref,
            metadata=metadata,
        )
        return str(by_name["id"])
    return create_repository(
        store,
        owner=resolved_owner,
        name=resolved_name,
        provider="github",
        github_id=github_id,
        default_branch=default_ref,
        is_fork=bool(metadata.get("isFork")),
        metadata=metadata,
    )


def discover_issue(
    store: Store,
    gh: GhClient,
    *,
    owner: str,
    name: str,
    number: int,
    actor: str = "engine",
) -> dict:
    repository_id = upsert_github_repository(store, gh, owner, name)
    thread = gh.issue_thread(owner, name, number)
    issue = thread["issue"]
    snapshot_id = snapshots.record_snapshot(
        store,
        repository_id=repository_id,
        kind="issue",
        source_ref=str(number),
        payload=thread,
        complete=bool(thread["complete"]),
        page_count=int(thread["comments_page"]["page_count"])
        + int(thread["timeline_page"]["page_count"]),
        item_count=len(thread["comments"]) + len(thread["timeline"]),
        truncated=not bool(thread["complete"]),
        unknown_reason=thread.get("unknown_reason"),
        metadata={"associated_prs": len(thread["associated_pull_requests"])},
        actor=actor,
    )
    metadata = {
        "snapshot_id": snapshot_id,
        "complete": bool(thread["complete"]),
        "labels": [label.get("name") for label in issue.get("labels", [])],
        "assignees": [user.get("login") for user in issue.get("assignees", [])],
        "state": issue.get("state"),
        "associated_prs": thread["associated_pull_requests"],
        "unknown_reason": thread.get("unknown_reason"),
    }
    candidate_id = create_candidate(
        store,
        repository_id=repository_id,
        source="issue",
        source_ref=str(number),
        title=str(issue.get("title") or f"Issue #{number}"),
        url=issue.get("html_url"),
        metadata=metadata,
        actor=actor,
    )
    return {
        "repository_id": repository_id,
        "candidate_id": candidate_id,
        "snapshot_id": snapshot_id,
        "complete": bool(thread["complete"]),
        "associated_pull_requests": thread["associated_pull_requests"],
        "unknown_reason": thread.get("unknown_reason"),
    }


def triage_candidate(
    store: Store,
    candidate_id: str,
    *,
    verdict: str,
    rationale: str,
    revisit_after: str | None = None,
    actor: str = "engine",
) -> None:
    assess_candidate(
        store,
        candidate_id,
        verdict=verdict,
        rationale=rationale,
        revisit_after=revisit_after,
        actor=actor,
    )


def create_task_from_candidate(
    store: Store,
    candidate_id: str,
    *,
    kind: str,
    title: str | None = None,
    priority: int = 100,
    actor: str = "engine",
) -> str:
    candidate = get_candidate(store, candidate_id)
    if not candidate_is_ready(store, candidate_id):
        raise ValidationError("candidate is not explicitly triaged ready")
    return create_task(
        store,
        repository_id=str(candidate["repository_id"]),
        candidate_id=candidate_id,
        kind=kind,
        title=title or str(candidate["title"]),
        stage="triaged",
        execution_status="idle",
        next_action="investigate repository context and overlapping work",
        priority=priority,
        actor=actor,
    )


def _policy_complete(policy: dict) -> tuple[bool, str | None]:
    unknown = [
        item for item in policy.get("files", []) if item.get("unknown") is not None
    ]
    if unknown:
        return False, f"{len(unknown)} policy file lookup(s) failed"
    return True, None


def rank_overlap_candidates(query: str, results: list[dict]) -> list[dict]:
    """Explainable overlap ranking; unknown dimensions stay explicit."""
    import re

    stop = {
        "the", "and", "for", "with", "from", "this", "that", "into", "when",
        "where", "while", "without", "widget", "fix", "issue",
    }
    terms = {
        token
        for token in re.findall(r"[a-z0-9_]+", query.lower())
        if len(token) > 2 and token not in stop
    }
    ranked = []
    for item in results:
        title = str(item.get("title") or "").lower()
        title_terms = set(re.findall(r"[a-z0-9_]+", title))
        overlap = sorted(terms & title_terms)
        reasons = [f"title_overlap:{','.join(overlap)}"] if overlap else []
        if item.get("state") in ("open", "merged", "closed"):
            reasons.append(f"state:{item['state']}")
        if item.get("updated_at"):
            reasons.append(f"updated_at:{item['updated_at']}")
        reasons.append("ranking_limit:GitHub search order plus title terms; no semantic proof")
        ranked.append(
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "state": item.get("state"),
                "url": item.get("url"),
                "score_terms": len(overlap),
                "reasons": reasons,
            }
        )
    return sorted(ranked, key=lambda item: (-item["score_terms"], item["number"] or 0))


def investigate_task(
    store: Store,
    gh: GhClient,
    *,
    task_id: str,
    owner: str | None = None,
    name: str | None = None,
    dedup_query: str | None = None,
    actor: str = "engine",
) -> dict:
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    owner = owner or str(repository["owner"])
    name = name or str(repository["name"])
    workspace = latest_workspace(store, task_id)
    if workspace is None:
        raise ValidationError(
            "record a registered worktree/workspace before investigation"
        )
    fingerprint = str(workspace["fingerprint"])
    repository_id = upsert_github_repository(store, gh, owner, name)
    metadata = gh.repo_metadata(owner, name)
    default_ref = (metadata.get("defaultBranchRef") or {}).get("name") or "main"
    query = dedup_query or str(task["title"])
    dedup = gh.search_pull_requests(owner, name, query, state="all")
    dedup_snapshot = snapshots.record_snapshot(
        store,
        repository_id=repository_id,
        task_id=task_id,
        kind="dedup",
        source_ref=str(task["candidate_id"] or ""),
        query=dedup.get("query"),
        payload=dedup,
        complete=bool(dedup.get("complete")),
        page_count=int(dedup.get("page_count", 0)),
        item_count=int(dedup.get("item_count", 0)),
        truncated=bool(dedup.get("truncated")),
        unknown_reason=dedup.get("unknown_reason"),
        metadata={"state": "all", "result_count": len(dedup.get("results", []))},
        actor=actor,
    )
    outcome = "complete" if dedup.get("complete") else "incomplete"
    ranked = rank_overlap_candidates(query, dedup.get("results", []))
    dedup_evidence = evidence.record_observation(
        store,
        task_id=task_id,
        category="dedup",
        statement=(
            f"Dedup search returned {len(dedup.get('results', []))} PR(s) for "
            f"{query!r}; complete={dedup.get('complete')}; "
            "an empty result is not proof that duplication is impossible"
        ),
        source="gh-search",
        subject_fingerprint=fingerprint,
        snapshot=dedup_snapshot,
        metadata={
            "snapshot_id": dedup_snapshot,
            "query": dedup.get("query"),
            "complete": bool(dedup.get("complete")),
            "outcome": outcome,
            "unknown_reason": dedup.get("unknown_reason"),
            "results": ranked,
            "zero_result_is_not_proof": True,
            "ranking_unknown": "no semantic model was used",
        },
        actor=actor,
    )
    policy = gh.repo_policy(owner, name, default_ref)
    policy_ok, policy_unknown = _policy_complete(policy)
    policy_snapshot = snapshots.record_snapshot(
        store,
        repository_id=repository_id,
        task_id=task_id,
        kind="policy",
        source_ref=default_ref,
        payload=policy,
        complete=policy_ok,
        item_count=len(policy.get("files", [])),
        truncated=False,
        unknown_reason=policy_unknown,
        metadata={"ref": default_ref},
        actor=actor,
    )
    policy_evidence = evidence.record_observation(
        store,
        task_id=task_id,
        category="policy",
        statement=(
            f"Contribution policy inspected at {default_ref}; complete={policy_ok}"
        ),
        source="gh-contents",
        subject_fingerprint=fingerprint,
        snapshot=policy_snapshot,
        metadata={
            "snapshot_id": policy_snapshot,
            "complete": policy_ok,
            "outcome": "complete" if policy_ok else "incomplete",
            "unknown_reason": policy_unknown,
            "files": [
                {"path": item.get("path"), "found": item.get("found")}
                for item in policy.get("files", [])
            ],
        },
        actor=actor,
    )
    stage = str(task["stage"])
    current = plans.current_plan(store, task_id)
    if current is not None:
        next_action = (
            "verify required checks and publish"
            if stage in ("verifying", "publishing")
            else "implement the accepted plan"
        )
    else:
        next_action = "create a scoped plan with acceptance criteria"
    if stage == "triaged":
        update_task(
            store,
            task_id,
            stage="investigating",
            next_action=next_action,
            actor=actor,
        )
    elif stage != "archived":
        update_task(
            store,
            task_id,
            next_action=next_action,
            actor=actor,
        )
    return {
        "dedup_snapshot_id": dedup_snapshot,
        "dedup_evidence_id": dedup_evidence,
        "dedup_complete": bool(dedup.get("complete")),
        "dedup_results": dedup.get("results", []),
        "policy_snapshot_id": policy_snapshot,
        "policy_evidence_id": policy_evidence,
        "policy_complete": policy_ok,
        "fingerprint": fingerprint,
        "overlap_disposition_required": bool(dedup.get("item_count", 0)),
    }


def record_overlap(
    store: Store,
    *,
    task_id: str,
    disposition: str,
    reason: str,
    source: str = "dedup",
    evidence_id: str | None = None,
    actor: str = "engine",
) -> str:
    if source == "dedup":
        snapshot = snapshots.latest_snapshot(store, task_id, "dedup")
        source = f"dedup:{snapshot['id']}" if snapshot is not None else "dedup:unknown"
    return snapshots.record_overlap_disposition(
        store,
        task_id=task_id,
        source=source,
        disposition=disposition,
        reason=reason,
        evidence_id=evidence_id,
        actor=actor,
    )


def observation_freshness(
    store: Store, task_id: str, *, max_age_seconds: int = 86400
) -> dict:
    from .ids import parse_time

    workspace = latest_workspace(store, task_id)
    fingerprint = str(workspace["fingerprint"]) if workspace else None
    now = store.now()
    result = {"fingerprint": fingerprint, "dedup": False, "policy": False, "details": {}}
    if fingerprint is None:
        return result
    for category in ("dedup", "policy"):
        row = store.one(
            """
            SELECT * FROM evidence
             WHERE task_id = ? AND kind = 'observation' AND category = ? AND current = 1
             ORDER BY observed_at DESC, rowid DESC LIMIT 1
            """,
            (task_id, category),
        )
        fresh = False
        metadata = {}
        if row is not None and row["subject_fingerprint"] == fingerprint:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except json.JSONDecodeError:
                metadata = {}
            age = (now - parse_time(row["observed_at"])).total_seconds()
            fresh = (
                0 <= age <= max_age_seconds
                and metadata.get("complete") is not False
                and metadata.get("outcome") not in ("incomplete", "unknown", "blocked", "stale")
            )
        result[category] = fresh
        result["details"][category] = {
            "evidence_id": str(row["id"]) if row is not None else None,
            "complete": metadata.get("complete"),
            "outcome": metadata.get("outcome"),
        }
    result["fresh"] = bool(result["dedup"] and result["policy"])
    return result


def long_paused(store: Store, task_id: str, *, hours: int = 12) -> bool:
    from .ids import parse_time

    row = store.one(
        "SELECT created_at FROM events WHERE task_id = ? AND event_type = 'task.paused' "
        "ORDER BY id DESC LIMIT 1",
        (task_id,),
    )
    if row is None:
        return False
    return (store.now() - parse_time(row["created_at"])).total_seconds() >= hours * 3600


def pause_task(store: Store, task_id: str, *, reason: str = "paused by user", actor: str = "engine") -> None:
    task = get_task(store, task_id)
    update_task(
        store,
        task_id,
        execution_status="paused",
        next_action=task["next_action"] or "resume the current phase",
        blocked_reason=None,
        waiting_reason=None,
        actor=actor,
    )
    record_event(
        store, "task", task_id, "task.paused", task_id=task_id,
        payload={"reason": reason}, actor=actor,
    )


def resume_task(
    store: Store,
    task_id: str,
    *,
    next_action: str | None = None,
    actor: str = "engine",
) -> None:
    task = get_task(store, task_id)
    update_task(
        store,
        task_id,
        execution_status="queued",
        next_action=next_action or task["next_action"] or "continue from the saved workspace",
        blocked_reason=None,
        waiting_reason=None,
        actor=actor,
    )


def cancel_task(store: Store, task_id: str, *, reason: str, actor: str = "engine") -> None:
    tasks.archive_task(store, task_id, outcome="withdrawn", actor=actor)
    leases.release_task_work_leases(store, task_id, actor=actor)
    record_event(
        store, "task", task_id, "task.cancelled", task_id=task_id,
        payload={"reason": reason, "outcome": "withdrawn"}, actor=actor,
    )


def status_report(store: Store, task_id: str) -> dict:
    task = get_task(store, task_id)
    plan = plans.current_plan(store, task_id)
    review = reviews.latest_review(store, task_id)
    prs = store.all(
        "SELECT * FROM pull_requests WHERE task_id = ? ORDER BY created_at, rowid",
        (task_id,),
    )
    checks = store.all(
        "SELECT id, name, kind, status, expected, exit_code, log_artifact_id, "
        "subject_fingerprint, environment_failure, status_reason, created_at "
        "FROM checks WHERE task_id = ? "
        "ORDER BY created_at DESC, rowid DESC",
        (task_id,),
    )
    evidence_rows = store.all(
        "SELECT id, kind, category, statement, source, observed_at, current, "
        "subject_fingerprint, metadata_json FROM evidence WHERE task_id = ? "
        "ORDER BY observed_at DESC, rowid DESC",
        (task_id,),
    )
    current_evidence = []
    for row in evidence_rows:
        if row["current"]:
            item = dict(row)
            try:
                item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            except json.JSONDecodeError:
                item["metadata"] = {}
            current_evidence.append(item)
    workspaces = store.all(
        "SELECT * FROM workspaces WHERE task_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    )
    operations = store.all(
        "SELECT id, action, target, state, attempts, error, unknown_reason, prepared_at "
        "FROM operations WHERE task_id = ? ORDER BY prepared_at DESC, rowid DESC",
        (task_id,),
    )
    grants = store.all(
        "SELECT g.id, g.identity, g.expires_at, g.revoked_at, "
        "(SELECT GROUP_CONCAT(action) FROM grant_actions ga WHERE ga.grant_id = g.id) AS actions "
        "FROM grants g WHERE g.task_id = ? ORDER BY g.created_at DESC",
        (task_id,),
    )
    latest_dedup = snapshots.latest_snapshot(store, task_id, "dedup")
    latest_policy = snapshots.latest_snapshot(store, task_id, "policy")
    latest_pr = snapshots.latest_snapshot(store, task_id, "pr_state")
    latest_overlap = snapshots.latest_overlap(store, task_id)
    return {
        "task": dict(task),
        "plan": dict(plan) if plan is not None else None,
        "criteria": [dict(row) for row in plans.get_criteria(store, str(plan["id"]))] if plan else [],
        "review": dict(review) if review is not None else None,
        "pull_requests": [dict(row) for row in prs],
        "checks": [dict(row) for row in checks],
        "evidence": current_evidence,
        "workspace": dict(workspaces[0]) if workspaces else None,
        "operations": [dict(row) for row in operations],
        "grants": [dict(row) for row in grants],
        "dedup_snapshot": dict(latest_dedup) if latest_dedup else None,
        "policy_snapshot": dict(latest_policy) if latest_policy else None,
        "pr_snapshot": dict(latest_pr) if latest_pr else None,
        "overlap": dict(latest_overlap) if latest_overlap else None,
        "leases": [dict(row) for row in store.all(
            "SELECT id, resource, owner, generation, expires_at, status FROM resource_leases "
            "WHERE resource = ? OR resource = 'heavy-worker' ORDER BY acquired_at DESC",
            (f"task:{task_id}",),
        )],
    }
