"""Bounded execution attempts and spend budgets."""

from __future__ import annotations

from .admission import admit_task_lease, admit_work
from .db import Store
from .errors import (
    BudgetExceeded,
    ConflictError,
    LeaseError,
    NotFoundError,
    StaleLease,
    ValidationError,
)
from .events import record_event
from .ids import new_id
from .leases import LeaseRef, validate_lease
from .tasks import get_task, update_task


def start_attempt(
    store: Store,
    task_id: str,
    lease: LeaseRef,
    *,
    plan_id: str | None = None,
    subject_fingerprint: str | None = None,
    notes: str | None = None,
    actor: str = "engine",
) -> str:
    """Start a fenced attempt without exceeding the task's attempt budget."""
    task = get_task(store, task_id)
    if task["stage"] == "archived":
        raise ValidationError("cannot start an attempt on an archived task")
    attempt_id = new_id("attempt")
    with store.tx(immediate=True):
        current = get_task(store, task_id)
        if current["stage"] == "archived":
            raise ValidationError("cannot start an attempt on an archived task")
        # Atomic admission: fence, expiry, ownership, and durable
        # reconciliation are rechecked under the writer lock.
        admit_work(store, lease, task_id)
        if plan_id is not None:
            plan = store.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
            if plan is None or plan["task_id"] != task_id:
                raise ValidationError("attempt plan does not belong to the task")
            if plan["status"] != "accepted":
                raise ValidationError("attempt plan must be currently accepted")
        if int(current["attempts_used"]) >= int(current["max_attempts"]):
            raise BudgetExceeded(
                f"task {task_id} exhausted {current['max_attempts']} attempts"
            )
        running = store.one(
            "SELECT id FROM execution_attempts WHERE task_id = ? AND status = 'running'",
            (task_id,),
        )
        if running is not None:
            raise ConflictError(f"task {task_id} already has a running attempt")
        update_task(
            store,
            task_id,
            execution_status="running",
            blocked_reason=None,
            waiting_reason=None,
            lease=lease,
            actor=actor,
        )
        number = int(current["attempts_used"]) + 1
        store.execute(
            "UPDATE tasks SET attempts_used = ?, updated_at = ? WHERE id = ?",
            (number, store.now_text(), task_id),
        )
        store.execute(
            """
            INSERT INTO execution_attempts(id, task_id, plan_id, number, status,
                                           lease_id, subject_fingerprint, started_at, notes)
            VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?)
            """,
            (
                attempt_id,
                task_id,
                plan_id,
                number,
                lease.lease_id,
                subject_fingerprint,
                store.now_text(),
                notes,
            ),
        )
        record_event(
            store,
            "task",
            task_id,
            "task.attempt_started",
            task_id=task_id,
            payload={"attempt_id": attempt_id, "number": number},
            actor=actor,
        )
    return attempt_id


def get_attempt(store: Store, attempt_id: str):
    row = store.one("SELECT * FROM execution_attempts WHERE id = ?", (attempt_id,))
    if row is None:
        raise NotFoundError(f"attempt not found: {attempt_id}")
    return row


def finish_attempt(
    store: Store,
    attempt_id: str,
    *,
    status: str,
    lease: LeaseRef | None = None,
    notes: str | None = None,
    actor: str = "engine",
) -> None:
    if status not in ("succeeded", "failed", "interrupted", "abandoned"):
        raise ValidationError(f"invalid attempt result: {status}")
    with store.tx(immediate=True):
        attempt = get_attempt(store, attempt_id)
        if attempt["status"] != "running":
            raise ConflictError(f"attempt {attempt_id} is not running")
        if lease is not None:
            validate_lease(store, lease)
            if lease.resource != f"task:{attempt['task_id']}":
                raise LeaseError(
                    f"lease {lease.lease_id} covers {lease.resource}, not this task"
                )
            if attempt["lease_id"] not in (None, lease.lease_id):
                raise StaleLease("attempt is fenced to a different lease")
        store.execute(
            """
            UPDATE execution_attempts
               SET status = ?, finished_at = ?, notes = COALESCE(?, notes)
             WHERE id = ? AND status = 'running'
            """,
            (status, store.now_text(), notes, attempt_id),
        )
        record_event(
            store,
            "task",
            str(attempt["task_id"]),
            "task.attempt_finished",
            task_id=str(attempt["task_id"]),
            payload={"attempt_id": attempt_id, "status": status},
            actor=actor,
        )


def fail_attempt(
    store: Store,
    attempt_id: str,
    *,
    next_action: str,
    lease: LeaseRef,
    notes: str | None = None,
    actor: str = "engine",
) -> None:
    """Record a failed attempt while keeping the contribution nonterminal."""
    attempt = get_attempt(store, attempt_id)
    with store.tx(immediate=True):
        finish_attempt(
            store, attempt_id, status="failed", lease=lease, notes=notes, actor=actor
        )
        update_task(
            store,
            str(attempt["task_id"]),
            execution_status="failed",
            next_action=next_action,
            blocked_reason=None,
            waiting_reason=None,
            lease=lease,
            actor=actor,
        )


def consume_budget(
    store: Store,
    task_id: str,
    cents: int,
    *,
    lease: LeaseRef | None = None,
    actor: str = "engine",
) -> int:
    if cents < 0:
        raise ValidationError("budget consumption cannot be negative")
    with store.tx(immediate=True):
        if lease is not None:
            admit_task_lease(store, lease, task_id)
        task = get_task(store, task_id)
        budget = task["budget_cents"]
        spent = int(task["spent_cents"])
        if budget is not None and spent + cents > int(budget):
            raise BudgetExceeded(
                f"task {task_id} budget {budget} cents would be exceeded "
                f"({spent} spent, {cents} requested)"
            )
        store.execute(
            "UPDATE tasks SET spent_cents = spent_cents + ?, updated_at = ? WHERE id = ?",
            (cents, store.now_text(), task_id),
        )
        record_event(
            store,
            "task",
            task_id,
            "task.budget_consumed",
            task_id=task_id,
            payload={"cents": cents},
            actor=actor,
        )
    return spent + cents


def list_attempts(store: Store, task_id: str) -> list:
    return store.all(
        "SELECT * FROM execution_attempts WHERE task_id = ? ORDER BY number",
        (task_id,),
    )
