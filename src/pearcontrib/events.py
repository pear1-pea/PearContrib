"""Append-only domain events."""

from __future__ import annotations

from typing import Any

from .db import Store
from .ids import canonical_json


def record_event(
    store: Store,
    entity_type: str,
    entity_id: str,
    event_type: str,
    *,
    task_id: str | None = None,
    payload: Any | None = None,
    actor: str = "engine",
) -> int:
    """Append an event; events cannot be updated or deleted."""
    with store.tx():
        cursor = store.execute(
            """
            INSERT INTO events(entity_type, entity_id, task_id, event_type,
                               payload_json, actor, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_type,
                entity_id,
                task_id,
                event_type,
                canonical_json(payload or {}),
                actor,
                store.now_text(),
            ),
        )
        return int(cursor.lastrowid)


def list_events(
    store: Store,
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    task_id: str | None = None,
) -> list:
    clauses: list[str] = []
    parameters: list[Any] = []
    if entity_type is not None:
        clauses.append("entity_type = ?")
        parameters.append(entity_type)
    if entity_id is not None:
        clauses.append("entity_id = ?")
        parameters.append(entity_id)
    if task_id is not None:
        clauses.append("task_id = ?")
        parameters.append(task_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return store.all(f"SELECT * FROM events{where} ORDER BY id", parameters)
