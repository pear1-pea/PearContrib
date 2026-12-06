"""Contribution task lifecycle and task-state consistency."""

from __future__ import annotations

import sqlite3
from typing import Any

from .admission import admit_task_lease
from .db import Store
from .errors import ConflictError, NotFoundError, ValidationError
from .events import record_event
from .ids import canonical_json, new_id
from .leases import LeaseRef
from .transitions import (
    TERMINAL_OUTCOMES,
    assert_execution_transition,
    assert_kind,
    assert_stage_transition,
    validate_task_state,
)
from .util import UNSET, require_text


def create_task(
    store: Store,
    *,
    repository_id: str,
    kind: str,
    title: str,
    next_action: str | None = None,
    blocked_reason: str | None = None,
    waiting_reason: str | None = None,
    wake_at: str | None = None,
    stage: str = "discovered",
    execution_status: str = "idle",
    outcome: str | None = None,
    candidate_id: str | None = None,
    priority: int = 100,
    max_attempts: int = 3,
    budget_cents: int | None = None,
    metadata: dict[str, Any] | None = None,
    actor: str = "engine",
) -> str:
    """Create a task; a nonterminal task must be actionable or explicitly blocked."""
    assert_kind(kind)
    title = require_text(title, "title")
    if store.one("SELECT 1 FROM repositories WHERE id = ?", (repository_id,)) is None:
        raise NotFoundError(f"repository not found: {repository_id}")
    if candidate_id is not None:
        candidate = store.one(
            "SELECT repository_id FROM candidates WHERE id = ?", (candidate_id,)
        )
        if candidate is None:
            raise NotFoundError(f"candidate not found: {candidate_id}")
        if candidate["repository_id"] != repository_id:
            raise ValidationError("candidate belongs to a different repository")
    validate_task_state(
        stage=stage,
        execution_status=execution_status,
        outcome=outcome,
        next_action=next_action,
        blocked_reason=blocked_reason,
        waiting_reason=waiting_reason,
    )
    if max_attempts <= 0:
        raise ValidationError("max_attempts must be positive")
    if priority < 0:
        raise ValidationError("priority must be non-negative")
    task_id = new_id("task")
    now = store.now_text()
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO tasks(id, repository_id, candidate_id, kind, title, stage,
                              execution_status, outcome, blocked_reason, waiting_reason,
                              wake_at, next_action, priority, attempts_used,
                              max_attempts, budget_cents, spent_cents, metadata_json,
                              created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?, ?, ?)
            """,
            (
                task_id,
                repository_id,
                candidate_id,
                kind,
                title,
                stage,
                execution_status,
                outcome,
                blocked_reason,
                waiting_reason,
                wake_at,
                next_action,
                priority,
                max_attempts,
                budget_cents,
                canonical_json(metadata or {}),
                now,
                now,
            ),
        )
        record_event(
            store,
            "task",
            task_id,
            "task.created",
            task_id=task_id,
            payload={"stage": stage, "kind": kind, "repository_id": repository_id},
            actor=actor,
        )
    return task_id


def get_task(store: Store, task_id: str):
    row = store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if row is None:
        raise NotFoundError(f"task not found: {task_id}")
    return row


def list_tasks(
    store: Store,
    *,
    repository_id: str | None = None,
    stage: str | None = None,
    execution_status: str | None = None,
) -> list:
    clauses: list[str] = []
    parameters: list[Any] = []
    for column, value in (
        ("repository_id", repository_id),
        ("stage", stage),
        ("execution_status", execution_status),
    ):
        if value is not None:
            clauses.append(f"{column} = ?")
            parameters.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return store.all(f"SELECT * FROM tasks{where} ORDER BY priority, created_at, rowid", parameters)


def update_task(
    store: Store,
    task_id: str,
    *,
    stage: Any = UNSET,
    execution_status: Any = UNSET,
    outcome: Any = UNSET,
    next_action: Any = UNSET,
    blocked_reason: Any = UNSET,
    waiting_reason: Any = UNSET,
    wake_at: Any = UNSET,
    priority: Any = UNSET,
    max_attempts: Any = UNSET,
    metadata: Any = UNSET,
    lease: LeaseRef | None = None,
    actor: str = "engine",
) -> None:
    """Update task state after validating transitions and invariants."""
    row = get_task(store, task_id)
    fields = {
        "stage": stage,
        "execution_status": execution_status,
        "outcome": outcome,
        "next_action": next_action,
        "blocked_reason": blocked_reason,
        "waiting_reason": waiting_reason,
        "wake_at": wake_at,
        "priority": priority,
        "max_attempts": max_attempts,
        "metadata_json": metadata,
    }
    effective = {
        "stage": row["stage"],
        "execution_status": row["execution_status"],
        "outcome": row["outcome"],
        "next_action": row["next_action"],
        "blocked_reason": row["blocked_reason"],
        "waiting_reason": row["waiting_reason"],
        "wake_at": row["wake_at"],
        "priority": int(row["priority"]),
        "max_attempts": int(row["max_attempts"]),
    }
    changed: dict[str, Any] = {}
    for key, value in fields.items():
        if value is UNSET:
            continue
        if key == "metadata_json":
            value = canonical_json(value or {})
        if key in ("next_action", "blocked_reason", "waiting_reason") and value is not None:
            value = require_text(value, key)
        if key == "priority" and int(value) < 0:
            raise ValidationError("priority must be non-negative")
        if key == "max_attempts" and int(value) < int(row["attempts_used"]):
            raise ValidationError("max_attempts cannot be below attempts_used")
        effective[key] = value
        changed[key] = value
    if not changed:
        return
    try:
        assert_stage_transition(str(row["stage"]), str(effective["stage"]))
        assert_execution_transition(
            str(row["execution_status"]), str(effective["execution_status"])
        )
        if row["stage"] == "planning" and effective["stage"] == "implementing":
            accepted = store.one(
                "SELECT id FROM plans WHERE task_id = ? AND status = 'accepted'",
                (task_id,),
            )
            if accepted is None:
                raise ValidationError(
                    "cannot enter implementation without an accepted plan"
                )
        validate_task_state(
            stage=str(effective["stage"]),
            execution_status=str(effective["execution_status"]),
            outcome=effective["outcome"],
            next_action=effective["next_action"],
            blocked_reason=effective["blocked_reason"],
            waiting_reason=effective["waiting_reason"],
        )
    except ValidationError:
        raise
    changed["updated_at"] = store.now_text()
    columns = ", ".join(f"{column} = ?" for column in changed)
    try:
        with store.tx(immediate=True):
            if lease is not None:
                # Recheck fence, expiry, resource/task consistency, and durable
                # reconciliation under the writer lock.
                admit_task_lease(store, lease, task_id)
            store.execute(
                f"UPDATE tasks SET {columns} WHERE id = ?",
                (*changed.values(), task_id),
            )
            record_event(
                store,
                "task",
                task_id,
                "task.updated",
                task_id=task_id,
                payload={"before": dict(row), "changed": changed},
                actor=actor,
            )
    except sqlite3.IntegrityError as exc:
        raise ConflictError(f"task update violates durable state: {exc}") from exc


def archive_task(
    store: Store,
    task_id: str,
    *,
    outcome: str,
    lease: LeaseRef | None = None,
    actor: str = "engine",
) -> None:
    if outcome not in TERMINAL_OUTCOMES:
        raise ValidationError(f"unknown terminal outcome: {outcome}")
    execution_status = "completed" if outcome in ("merged", "closed_unmerged") else "cancelled"
    update_task(
        store,
        task_id,
        stage="archived",
        execution_status=execution_status,
        outcome=outcome,
        next_action=None,
        blocked_reason=None,
        waiting_reason=None,
        wake_at=None,
        lease=lease,
        actor=actor,
    )


def block_task(
    store: Store,
    task_id: str,
    reason: str,
    *,
    wake_at: str | None = None,
    lease: LeaseRef | None = None,
    actor: str = "engine",
) -> None:
    update_task(
        store,
        task_id,
        execution_status="blocked",
        blocked_reason=require_text(reason, "blocked_reason"),
        waiting_reason=None,
        wake_at=wake_at,
        lease=lease,
        actor=actor,
    )


def wait_task(
    store: Store,
    task_id: str,
    reason: str,
    *,
    wake_at: str | None = None,
    lease: LeaseRef | None = None,
    actor: str = "engine",
) -> None:
    update_task(
        store,
        task_id,
        execution_status="waiting",
        waiting_reason=require_text(reason, "waiting_reason"),
        blocked_reason=None,
        wake_at=wake_at,
        lease=lease,
        actor=actor,
    )


def resume_task(
    store: Store,
    task_id: str,
    next_action: str,
    *,
    lease: LeaseRef | None = None,
    actor: str = "engine",
) -> None:
    update_task(
        store,
        task_id,
        execution_status="queued",
        next_action=require_text(next_action, "next_action"),
        blocked_reason=None,
        waiting_reason=None,
        wake_at=None,
        lease=lease,
        actor=actor,
    )
