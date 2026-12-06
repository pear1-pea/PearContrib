"""Priority queue helpers backed by task state and fenced leases."""

from __future__ import annotations

import json

from .admission import admit_work
from .db import Store
from .events import record_event
from .ids import parse_time
from .leases import Lease, acquire_work_leases
from .tasks import update_task
from .util import require_text


def enqueue_task(
    store: Store,
    task_id: str,
    *,
    next_action: str,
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
        actor=actor,
    )


def _queue_metadata(row) -> dict:
    try:
        return json.loads(row["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


def _queue_rank(store: Store, row, now):
    metadata = _queue_metadata(row)
    queue_class = str(
        metadata.get("queue_class")
        or metadata.get("queue_reason")
        or ""
    ).lower()
    if metadata.get("user_directed") or queue_class in ("user", "user_direction"):
        bucket = 0
    elif queue_class == "feedback" or row["stage"] == "follow_up" or store.one(
        "SELECT 1 FROM pull_requests WHERE task_id = ? LIMIT 1", (row["id"],)
    ) is not None:
        bucket = 1
    else:
        bucket = 2
    age_days = max(0.0, (now - parse_time(row["created_at"])).total_seconds() / 86400.0)
    ageing_bonus = min(int(age_days), 30)
    return (bucket, int(row["priority"]) - ageing_bonus, row["created_at"], row["id"])


def next_queued_task(store: Store):
    rows = store.all(
        "SELECT * FROM tasks WHERE execution_status = 'queued' AND stage <> 'archived'"
    )
    if not rows:
        return None
    now = store.now()
    return sorted(rows, key=lambda row: _queue_rank(store, row, now))[0]


def claim_next_queued_task(
    store: Store,
    *,
    owner: str,
    ttl_seconds: int,
) -> tuple[str, list[Lease]] | None:
    """Atomically claim the highest-priority queued task and its resources."""
    owner = require_text(owner, "owner")
    with store.tx(immediate=True):
        queued = next_queued_task(store)
        if queued is None:
            return None
        task_id = str(queued["id"])
        leases = acquire_work_leases(store, task_id, owner, ttl_seconds)
        task_lease = next(
            lease for lease in leases if lease.resource == f"task:{task_id}"
        )
        admit_work(store, task_lease.ref, task_id)
        update_task(
            store,
            task_id,
            execution_status="running",
            lease=task_lease.ref,
            actor=owner,
        )
        record_event(
            store,
            "task",
            task_id,
            "task.claimed",
            task_id=task_id,
            payload={
                "owner": owner,
                "leases": [lease.ref.__dict__ for lease in leases],
            },
            actor=owner,
        )
        return task_id, leases
