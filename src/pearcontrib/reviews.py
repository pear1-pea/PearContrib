"""Review decisions tied to an accepted plan and checkpoint."""

from __future__ import annotations

from .db import Store
from .errors import ValidationError
from .events import record_event
from .ids import new_id
from .util import require_text


def create_review(
    store: Store,
    *,
    task_id: str,
    plan_id: str,
    reviewer: str,
    decision: str,
    subject_fingerprint: str,
    summary: str | None = None,
    actor: str = "engine",
) -> str:
    reviewer = require_text(reviewer, "reviewer")
    subject_fingerprint = require_text(subject_fingerprint, "subject_fingerprint")
    if decision not in ("approved", "changes_requested"):
        raise ValidationError(f"invalid review decision: {decision}")
    plan = store.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if plan is None or plan["task_id"] != task_id:
        raise ValidationError("review plan does not belong to the task")
    if plan["status"] != "accepted":
        raise ValidationError("reviews must target the currently accepted plan")
    review_id = new_id("review")
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO reviews(id, task_id, plan_id, reviewer, decision, summary,
                                subject_fingerprint, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'current', ?)
            """,
            (
                review_id,
                task_id,
                plan_id,
                reviewer,
                decision,
                summary,
                subject_fingerprint,
                store.now_text(),
            ),
        )
        record_event(
            store,
            "review",
            review_id,
            "review.recorded",
            task_id=task_id,
            payload={"decision": decision, "plan_id": plan_id},
            actor=actor,
        )
    return review_id


def latest_review(store: Store, task_id: str):
    return store.one(
        """
        SELECT * FROM reviews WHERE task_id = ?
         ORDER BY created_at DESC, rowid DESC LIMIT 1
        """,
        (task_id,),
    )


def list_reviews(store: Store, task_id: str) -> list:
    return store.all(
        "SELECT * FROM reviews WHERE task_id = ? ORDER BY created_at, id", (task_id,)
    )
