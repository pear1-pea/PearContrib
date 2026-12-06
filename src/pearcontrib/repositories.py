"""Repository identity and candidate triage records."""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import Store
from .errors import ConflictError, NotFoundError, ValidationError
from .events import record_event
from .fingerprint import repository_fingerprint
from .ids import canonical_json, new_id
from .util import UNSET, require_text


def create_repository(
    store: Store,
    *,
    owner: str,
    name: str,
    provider: str = "github",
    github_id: str | None = None,
    default_branch: str | None = None,
    is_fork: bool = False,
    metadata: dict[str, Any] | None = None,
    actor: str = "engine",
) -> str:
    owner = require_text(owner, "owner")
    name = require_text(name, "name")
    provider = require_text(provider, "provider")
    repository_id = new_id("repo")
    now = store.now_text()
    try:
        with store.tx(immediate=True):
            store.execute(
                """
                INSERT INTO repositories(id, provider, github_id, owner, name,
                                        default_branch, is_fork, metadata_json,
                                        created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repository_id,
                    provider,
                    github_id,
                    owner,
                    name,
                    default_branch,
                    int(bool(is_fork)),
                    canonical_json(metadata or {}),
                    now,
                    now,
                ),
            )
            record_event(
                store,
                "repository",
                repository_id,
                "repository.created",
                payload={"provider": provider, "owner": owner, "name": name},
                actor=actor,
            )
    except sqlite3.IntegrityError as exc:
        raise ConflictError(f"repository already exists: {provider}:{owner}/{name}") from exc
    return repository_id


def get_repository(store: Store, repository_id: str):
    row = store.one("SELECT * FROM repositories WHERE id = ?", (repository_id,))
    if row is None:
        raise NotFoundError(f"repository not found: {repository_id}")
    return row


def find_repository(store: Store, provider: str, owner: str, name: str):
    return store.one(
        "SELECT * FROM repositories WHERE provider = ? AND owner = ? AND name = ?",
        (provider, owner, name),
    )


def current_repository_fingerprint(store: Store, repository_id: str) -> str:
    row = get_repository(store, repository_id)
    return repository_fingerprint(
        str(row["provider"]), row["github_id"], str(row["owner"]), str(row["name"])
    )


def update_repository(
    store: Store,
    repository_id: str,
    *,
    github_id: Any = UNSET,
    owner: Any = UNSET,
    name: Any = UNSET,
    default_branch: Any = UNSET,
    metadata: Any = UNSET,
    actor: str = "engine",
) -> None:
    row = get_repository(store, repository_id)
    changes: dict[str, Any] = {}
    if github_id is not UNSET:
        changes["github_id"] = github_id
    if owner is not UNSET:
        changes["owner"] = require_text(owner, "owner")
    if name is not UNSET:
        changes["name"] = require_text(name, "name")
    if default_branch is not UNSET:
        changes["default_branch"] = default_branch
    if metadata is not UNSET:
        changes["metadata_json"] = canonical_json(metadata or {})
    if not changes:
        return
    changes["updated_at"] = store.now_text()
    columns = ", ".join(f"{column} = ?" for column in changes)
    try:
        with store.tx(immediate=True):
            store.execute(
                f"UPDATE repositories SET {columns} WHERE id = ?",
                (*changes.values(), repository_id),
            )
            record_event(
                store,
                "repository",
                repository_id,
                "repository.updated",
                payload={"before": dict(row), "after": changes},
                actor=actor,
            )
    except sqlite3.IntegrityError as exc:
        raise ConflictError("repository identity update conflicts with another repository") from exc


def create_candidate(
    store: Store,
    *,
    repository_id: str,
    source: str,
    title: str,
    source_ref: str | None = None,
    url: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor: str = "engine",
) -> str:
    get_repository(store, repository_id)
    source = require_text(source, "source")
    title = require_text(title, "title")
    candidate_id = new_id("cand")
    now = store.now_text()
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO candidates(id, repository_id, source, source_ref, title, url,
                                   status, metadata_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)
            """,
            (
                candidate_id,
                repository_id,
                source,
                source_ref,
                title,
                url,
                canonical_json(metadata or {}),
                now,
                now,
            ),
        )
        record_event(
            store,
            "candidate",
            candidate_id,
            "candidate.created",
            payload={"repository_id": repository_id, "source": source},
            actor=actor,
        )
    return candidate_id


def get_candidate(store: Store, candidate_id: str):
    row = store.one("SELECT * FROM candidates WHERE id = ?", (candidate_id,))
    if row is None:
        raise NotFoundError(f"candidate not found: {candidate_id}")
    return row


_ASSESSMENT_STATUS = {
    "ready": "ready",
    "reject": "rejected",
    "revisit": "revisit",
    "needs_investigation": "assessing",
}


def assess_candidate(
    store: Store,
    candidate_id: str,
    *,
    verdict: str,
    rationale: str,
    source: str | None = None,
    revisit_after: str | None = None,
    actor: str = "engine",
) -> None:
    """Record an explicit assessment; readiness is never inferred from issue state."""
    if verdict not in _ASSESSMENT_STATUS:
        raise ValidationError(f"invalid candidate verdict: {verdict}")
    rationale = require_text(rationale, "rationale")
    get_candidate(store, candidate_id)
    status = _ASSESSMENT_STATUS[verdict]
    now = store.now_text()
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO candidate_assessments(id, candidate_id, verdict, rationale,
                                              source, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (new_id("assess"), candidate_id, verdict, rationale, source, now),
        )
        store.execute(
            """
            UPDATE candidates
               SET status = ?, rejection_reason = ?, revisit_after = ?, updated_at = ?
             WHERE id = ?
            """,
            (
                status,
                rationale if verdict == "reject" else None,
                revisit_after if verdict == "revisit" else None,
                now,
                candidate_id,
            ),
        )
        record_event(
            store,
            "candidate",
            candidate_id,
            "candidate.assessed",
            payload={"verdict": verdict, "rationale": rationale, "status": status},
            actor=actor,
        )


def candidate_is_ready(store: Store, candidate_id: str) -> bool:
    """Readiness requires an explicit ready assessment, not an empty assignee."""
    row = store.one(
        """
        SELECT 1
          FROM candidates c
          JOIN candidate_assessments a ON a.candidate_id = c.id
         WHERE c.id = ? AND c.status = 'ready' AND a.verdict = 'ready'
         LIMIT 1
        """,
        (candidate_id,),
    )
    return row is not None


def list_candidates(store: Store, repository_id: str, status: str | None = None) -> list:
    if status is None:
        return store.all(
            "SELECT * FROM candidates WHERE repository_id = ? ORDER BY created_at, id",
            (repository_id,),
        )
    return store.all(
        "SELECT * FROM candidates WHERE repository_id = ? AND status = ? ORDER BY created_at, id",
        (repository_id, status),
    )
