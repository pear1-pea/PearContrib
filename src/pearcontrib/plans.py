"""Versioned contribution plans and explicit acceptance criteria."""

from __future__ import annotations

from typing import Any, Iterable

from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .ids import new_id
from .util import require_text


def _criterion_payload(item: str | dict[str, Any]) -> tuple[str, str | None, bool]:
    if isinstance(item, str):
        return require_text(item, "criterion"), None, True
    if not isinstance(item, dict):
        raise ValidationError("acceptance criteria must be strings or mappings")
    statement = require_text(item.get("statement"), "criterion statement")
    check_kind = item.get("check_kind")
    if check_kind is not None:
        check_kind = require_text(str(check_kind), "criterion check_kind")
    required = bool(item.get("required", True))
    return statement, check_kind, required


def create_plan(
    store: Store,
    *,
    task_id: str,
    scope: str,
    criteria: Iterable[str | dict[str, Any]],
    summary: str | None = None,
    actor: str = "engine",
) -> str:
    """Create a new draft plan version with explicit scope and criteria."""
    scope = require_text(scope, "scope")
    task = store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if task is None:
        raise NotFoundError(f"task not found: {task_id}")
    if task["stage"] == "archived":
        raise ValidationError("cannot create a plan for an archived task")
    normalized = [_criterion_payload(item) for item in criteria]
    if not normalized:
        raise ValidationError("a plan needs at least one explicit acceptance criterion")
    plan_id = new_id("plan")
    with store.tx(immediate=True):
        version = int(
            store.scalar(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM plans WHERE task_id = ?",
                (task_id,),
            )
        )
        store.execute(
            """
            INSERT INTO plans(id, task_id, version, status, scope, summary, created_at)
            VALUES (?, ?, ?, 'draft', ?, ?, ?)
            """,
            (plan_id, task_id, version, scope, summary, store.now_text()),
        )
        for position, (statement, check_kind, required) in enumerate(normalized):
            store.execute(
                """
                INSERT INTO acceptance_criteria(id, plan_id, position, statement,
                                                check_kind, required)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (new_id("crit"), plan_id, position, statement, check_kind, int(required)),
            )
        record_event(
            store,
            "plan",
            plan_id,
            "plan.created",
            task_id=task_id,
            payload={"version": version, "scope": scope, "criteria": len(normalized)},
            actor=actor,
        )
    return plan_id


def get_plan(store: Store, plan_id: str):
    row = store.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if row is None:
        raise NotFoundError(f"plan not found: {plan_id}")
    return row


def get_criteria(store: Store, plan_id: str) -> list:
    return store.all(
        "SELECT * FROM acceptance_criteria WHERE plan_id = ? ORDER BY position, id",
        (plan_id,),
    )


def current_plan(store: Store, task_id: str):
    return store.one(
        "SELECT * FROM plans WHERE task_id = ? AND status = 'accepted'", (task_id,)
    )


def list_plans(store: Store, task_id: str) -> list:
    return store.all(
        "SELECT * FROM plans WHERE task_id = ? ORDER BY version", (task_id,)
    )


def accept_plan(
    store: Store,
    plan_id: str,
    *,
    accepted_by: str,
    actor: str = "engine",
) -> None:
    """Accept a plan and invalidate decisions that depended on its predecessor."""
    accepted_by = require_text(accepted_by, "accepted_by")
    plan = get_plan(store, plan_id)
    if plan["status"] != "draft":
        raise ValidationError(f"only draft plans can be accepted, not {plan['status']}")
    task = store.one("SELECT * FROM tasks WHERE id = ?", (plan["task_id"],))
    if task is None:
        raise NotFoundError(f"task not found: {plan['task_id']}")
    if task["stage"] == "archived":
        raise ValidationError("cannot accept a plan for an archived task")
    criteria = get_criteria(store, plan_id)
    if not criteria:
        raise ValidationError("cannot accept a plan without acceptance criteria")
    if not str(plan["scope"]).strip():
        raise ValidationError("cannot accept a plan without scope")
    previous = current_plan(store, str(plan["task_id"]))
    now = store.now_text()
    with store.tx(immediate=True):
        if previous is not None:
            store.execute(
                "UPDATE plans SET status = 'superseded', superseded_by = ? WHERE id = ?",
                (plan_id, previous["id"]),
            )
            store.execute(
                """
                UPDATE checks SET status = 'stale', status_reason = 'plan superseded'
                 WHERE plan_id = ? AND status <> 'stale'
                """,
                (previous["id"],),
            )
            store.execute(
                """
                UPDATE evidence SET current = 0, superseded_at = ?,
                                    supersede_reason = 'plan superseded'
                 WHERE plan_id = ? AND current = 1
                """,
                (now, previous["id"]),
            )
            store.execute(
                "UPDATE reviews SET status = 'stale' WHERE plan_id = ? AND status = 'current'",
                (previous["id"],),
            )
            store.execute(
                """
                UPDATE grants SET revoked_at = ?
                 WHERE plan_id = ? AND revoked_at IS NULL
                """,
                (now, previous["id"]),
            )
            record_event(
                store,
                "plan",
                str(previous["id"]),
                "plan.superseded",
                task_id=str(plan["task_id"]),
                payload={"superseded_by": plan_id},
                actor=actor,
            )
        store.execute(
            """
            UPDATE plans SET status = 'accepted', accepted_at = ?, accepted_by = ?
             WHERE id = ? AND status = 'draft'
            """,
            (now, accepted_by, plan_id),
        )
        record_event(
            store,
            "plan",
            plan_id,
            "plan.accepted",
            task_id=str(plan["task_id"]),
            payload={
                "version": int(plan["version"]),
                "accepted_by": accepted_by,
                "criteria": len(criteria),
            },
            actor=actor,
        )


def reject_plan(store: Store, plan_id: str, *, reason: str, actor: str = "engine") -> None:
    plan = get_plan(store, plan_id)
    if plan["status"] != "draft":
        raise ValidationError("only draft plans can be rejected")
    with store.tx(immediate=True):
        store.execute("UPDATE plans SET status = 'rejected' WHERE id = ?", (plan_id,))
        record_event(
            store,
            "plan",
            plan_id,
            "plan.rejected",
            task_id=str(plan["task_id"]),
            payload={"reason": require_text(reason, "reason")},
            actor=actor,
        )
