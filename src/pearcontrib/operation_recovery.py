"""Operation recovery, reconciliation, and pending-work queries."""

from __future__ import annotations

from typing import Any

from . import leases
from .authorization import Authorizer
from .db import Store
from .errors import OperationError
from .events import record_event
from .ids import canonical_json
from .operations import get_operation
from .tasks import get_task
from .util import require_text


def mark_operation_unknown(
    store: Store, operation_id: str, reason: str, *, actor: str = "recovery"
) -> None:
    with store.tx(immediate=True):
        operation = get_operation(store, operation_id)
        if operation["state"] != "running":
            raise OperationError("only running operations can become unknown")
        now = store.now_text()
        store.execute(
            """
            UPDATE operations
               SET state = 'unknown', finished_at = ?, updated_at = ?,
                   unknown_reason = ?
             WHERE id = ? AND state = 'running'
            """,
            (now, now, require_text(reason, "reason"), operation_id),
        )
        leases.record_reconciliation(
            store, "operation", operation_id, "remote effect outcome is unknown"
        )
        record_event(
            store,
            "operation",
            operation_id,
            "operation.unknown",
            task_id=str(operation["task_id"]),
            payload={"reason": reason},
            actor=actor,
        )


def reconcile_operation(
    store: Store,
    authorizer: Authorizer,
    operation_id: str,
    *,
    identity: str,
    receipt: dict[str, Any],
    resolution: str,
    actor: str = "engine",
) -> None:
    """Record observed remote state without invoking the effect again."""
    with store.tx(immediate=True):
        operation = get_operation(store, operation_id)
        if operation["state"] != "unknown":
            raise OperationError("only unknown operations require reconciliation")
        task = get_task(store, str(operation["task_id"]))
        authorizer.require(
            identity=identity,
            action="read",
            repository_id=str(task["repository_id"]),
            task_id=str(operation["task_id"]),
        )
        now = store.now_text()
        receipt = dict(receipt)
        receipt.setdefault("resolution", require_text(resolution, "resolution"))
        store.execute(
            """
            UPDATE operations
               SET state = 'reconciled', reconciled_at = ?, updated_at = ?,
                   receipt_json = ?
             WHERE id = ? AND state = 'unknown'
            """,
            (now, now, canonical_json(receipt), operation_id),
        )
        store.execute(
            """
            UPDATE reconciliation_items
               SET resolved_at = ?, resolution = ?
             WHERE kind = 'operation' AND reference_id = ? AND resolved_at IS NULL
            """,
            (now, resolution, operation_id),
        )
        record_event(
            store,
            "operation",
            operation_id,
            "operation.reconciled",
            task_id=str(operation["task_id"]),
            payload={"receipt": receipt, "resolution": resolution},
            actor=actor,
        )


def list_operations(store: Store, task_id: str | None = None) -> list:
    if task_id is None:
        return store.all("SELECT * FROM operations ORDER BY prepared_at, rowid")
    return store.all(
        "SELECT * FROM operations WHERE task_id = ? ORDER BY prepared_at, rowid",
        (task_id,),
    )


def pending_operations(store: Store) -> list:
    return store.all(
        "SELECT * FROM operations WHERE state IN ('prepared','running','unknown') "
        "ORDER BY prepared_at, rowid"
    )
