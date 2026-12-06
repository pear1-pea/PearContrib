"""Bounded issue/repository screening without automatic claiming."""

from __future__ import annotations

import json

from .db import Store
from .events import record_event
from .github import GhClient
from .lifecycle import upsert_github_repository
from .repositories import create_candidate, get_candidate, list_candidates
from .snapshots import record_snapshot


def _existing_candidate(store: Store, repository_id: str, number):
    return store.one(
        "SELECT * FROM candidates WHERE repository_id = ? AND source = 'issue_search' "
        "AND source_ref = ?",
        (repository_id, str(number)),
    )


def screen_issues(
    store: Store,
    gh: GhClient,
    *,
    owner: str,
    name: str,
    query: str,
    state: str = "open",
    limit: int = 50,
    actor: str = "engine",
) -> dict:
    """Search issues and record candidates plus explicit screening dimensions."""
    if limit <= 0:
        raise ValueError("issue screening limit must be positive")
    repository_id = upsert_github_repository(store, gh, owner, name)
    result = gh.search_issues(owner, name, query, state=state)
    snapshot_id = record_snapshot(
        store,
        repository_id=repository_id,
        kind="issue_search",
        query=result.get("query"),
        payload=result,
        complete=bool(result.get("complete")),
        page_count=int(result.get("page_count", 0)),
        item_count=int(result.get("item_count", 0)),
        truncated=bool(result.get("truncated")),
        unknown_reason=result.get("unknown_reason"),
        metadata={"state": state, "limit": limit},
        actor=actor,
    )
    screened = []
    for item in result.get("results", [])[:limit]:
        number = item.get("number")
        existing = _existing_candidate(store, repository_id, number)
        metadata = {
            "snapshot_id": snapshot_id,
            "search_complete": bool(result.get("complete")),
            "unknown_reason": result.get("unknown_reason"),
            "labels": item.get("labels", []),
            "assignees": item.get("assignees", []),
            "comments": item.get("comments"),
            "updated_at": item.get("updated_at"),
            "screening": {
                "repo_scope": f"{owner}/{name}",
                "state": item.get("state"),
                "has_assignee": bool(item.get("assignees")),
                "note": "unassigned or stale is not proof the issue is available",
                "value_dimensions": [
                    "scope overlap risk",
                    "reproduction clarity",
                    "maintainer guidance",
                    "policy fit",
                    "estimated change size",
                ],
            },
        }
        if existing is None:
            candidate_id = create_candidate(
                store,
                repository_id=repository_id,
                source="issue_search",
                source_ref=str(number),
                title=str(item.get("title") or f"Issue #{number}"),
                url=item.get("url"),
                metadata=metadata,
                actor=actor,
            )
        else:
            candidate_id = str(existing["id"])
            store.execute(
                "UPDATE candidates SET metadata_json = ?, updated_at = ? WHERE id = ?",
                (
                    json.dumps(metadata, sort_keys=True),
                    store.now_text(),
                    candidate_id,
                ),
            )
        screened.append(
            {
                "candidate_id": candidate_id,
                "number": number,
                "title": item.get("title"),
                "url": item.get("url"),
                "state": item.get("state"),
                "labels": item.get("labels", []),
                "assignees": item.get("assignees", []),
                "comments": item.get("comments"),
                "screening": metadata["screening"],
            }
        )
    record_event(
        store,
        "repository",
        repository_id,
        "repository.issue_screening",
        payload={
            "query": result.get("query"),
            "complete": bool(result.get("complete")),
            "item_count": len(result.get("results", [])),
            "recorded_limit": limit,
        },
        actor=actor,
    )
    return {
        "repository_id": repository_id,
        "snapshot_id": snapshot_id,
        "query": result.get("query"),
        "complete": bool(result.get("complete")),
        "truncated": bool(result.get("truncated")),
        "unknown_reason": result.get("unknown_reason"),
        "total_count": result.get("total_count"),
        "returned": len(result.get("results", [])),
        "candidates": screened,
        "not_availability_proof": True,
    }


def candidate_listing(store: Store, repository_id: str, status: str | None = None):
    return [dict(row) for row in list_candidates(store, repository_id, status)]


def candidate_detail(store: Store, candidate_id: str) -> dict:
    candidate = dict(get_candidate(store, candidate_id))
    assessments = store.all(
        "SELECT * FROM candidate_assessments WHERE candidate_id = ? "
        "ORDER BY created_at, id",
        (candidate_id,),
    )
    candidate["assessments"] = [dict(row) for row in assessments]
    return candidate
