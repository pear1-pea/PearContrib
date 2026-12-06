"""Durable GitHub snapshots, overlap dispositions, and monitor ownership."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from .db import Store
from .errors import ConflictError, NotFoundError, ValidationError
from .events import record_event
from .ids import canonical_json, format_time, new_id, parse_time
from .util import require_text


def record_snapshot(
    store: Store,
    *,
    repository_id: str,
    kind: str,
    payload: dict[str, Any],
    task_id: str | None = None,
    source_ref: str | None = None,
    query: str | None = None,
    source: str = "gh",
    complete: bool,
    page_count: int = 0,
    item_count: int = 0,
    truncated: bool = False,
    unknown_reason: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor: str = "engine",
) -> str:
    snapshot_id = new_id("snap")
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO remote_snapshots(id, repository_id, task_id, kind,
                                         source_ref, query, source, fetched_at,
                                         page_count, item_count, complete,
                                         truncated, unknown_reason, payload_json,
                                         metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot_id,
                repository_id,
                task_id,
                require_text(kind, "kind"),
                source_ref,
                query,
                source,
                store.now_text(),
                int(page_count),
                int(item_count),
                int(bool(complete)),
                int(bool(truncated)),
                unknown_reason,
                canonical_json(payload),
                canonical_json(metadata or {}),
            ),
        )
        record_event(
            store,
            "remote_snapshot",
            snapshot_id,
            "remote_snapshot.recorded",
            task_id=task_id,
            payload={
                "kind": kind,
                "complete": bool(complete),
                "unknown_reason": unknown_reason,
            },
            actor=actor,
        )
    return snapshot_id


def latest_snapshot(store: Store, task_id: str, kind: str):
    return store.one(
        """
        SELECT * FROM remote_snapshots
         WHERE task_id = ? AND kind = ?
         ORDER BY fetched_at DESC, rowid DESC LIMIT 1
        """,
        (task_id, kind),
    )


def record_overlap_disposition(
    store: Store,
    *,
    task_id: str,
    source: str,
    disposition: str,
    reason: str,
    evidence_id: str | None = None,
    actor: str = "engine",
) -> str:
    if disposition not in ("duplicate", "partial", "continue_with_reason"):
        raise ValidationError(f"invalid overlap disposition: {disposition}")
    disposition_id = new_id("overlap")
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO overlap_dispositions(id, task_id, source, disposition,
                                             reason, evidence_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                disposition_id,
                task_id,
                require_text(source, "source"),
                disposition,
                require_text(reason, "reason"),
                evidence_id,
                store.now_text(),
            ),
        )
        record_event(
            store,
            "overlap",
            disposition_id,
            "overlap.dispositioned",
            task_id=task_id,
            payload={"disposition": disposition, "reason": reason},
            actor=actor,
        )
    return disposition_id


def latest_overlap(store: Store, task_id: str):
    return store.one(
        "SELECT * FROM overlap_dispositions WHERE task_id = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    )


def claim_monitor(
    store: Store, *, scope: str, owner: str, ttl_seconds: int = 3600
) -> str:
    scope = require_text(scope, "scope")
    owner = require_text(owner, "owner")
    if ttl_seconds <= 0:
        raise ValidationError("monitor ttl must be positive")
    with store.tx(immediate=True):
        row = store.one("SELECT * FROM monitor_claims WHERE scope = ?", (scope,))
        now = store.now()
        if row is not None and row["released_at"] is None:
            if row["owner"] != owner and parse_time(row["expires_at"]) > now:
                raise ConflictError(
                    f"monitor scope {scope!r} is owned by {row['owner']!r}"
                )
        expires = format_time(now + timedelta(seconds=ttl_seconds))
        claimed = store.now_text()
        store.execute(
            """
            INSERT INTO monitor_claims(scope, owner, claimed_at, expires_at, released_at)
            VALUES (?, ?, ?, ?, NULL)
            ON CONFLICT(scope) DO UPDATE SET owner = excluded.owner,
                claimed_at = excluded.claimed_at,
                expires_at = excluded.expires_at,
                released_at = NULL
            """,
            (scope, owner, claimed, expires),
        )
        return scope


def monitor_status(store: Store, scope: str) -> dict:
    row = store.one("SELECT * FROM monitor_claims WHERE scope = ?", (scope,))
    if row is None:
        return {"scope": scope, "owned": False}
    active = row["released_at"] is None and parse_time(row["expires_at"]) > store.now()
    return {
        "scope": scope,
        "owned": active,
        "owner": row["owner"],
        "expires_at": row["expires_at"],
    }


def release_monitor(store: Store, scope: str, *, owner: str) -> None:
    with store.tx(immediate=True):
        row = store.one("SELECT * FROM monitor_claims WHERE scope = ?", (scope,))
        if row is None:
            raise NotFoundError(f"monitor scope not found: {scope}")
        if row["owner"] != owner:
            raise ValidationError(
                f"monitor scope {scope!r} is owned by {row['owner']!r}, not {owner!r}"
            )
        store.execute(
            "UPDATE monitor_claims SET released_at = ? WHERE scope = ?",
            (store.now_text(), scope),
        )
