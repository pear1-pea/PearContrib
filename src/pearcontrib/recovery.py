"""Startup recovery for expired leases and interrupted operations."""

from __future__ import annotations

from dataclasses import dataclass, field

from . import leases
from .db import Store
from .events import record_event
from .ids import parse_time
from .operation_recovery import mark_operation_unknown


@dataclass
class RecoveryReport:
    expired_leases: list[str] = field(default_factory=list)
    unknown_operations: list[str] = field(default_factory=list)
    interrupted_attempts: list[str] = field(default_factory=list)
    pending_reconciliations: int = 0


def recover(store: Store, *, actor: str = "recovery") -> RecoveryReport:
    """Turn interrupted work into explicit unknowns before new writing begins.

    A running operation stays untouched while its lease remains active: an
    expired lease is the local signal that the previous writer may be gone.
    """
    report = RecoveryReport()
    for lease in leases.expire_due(store):
        report.expired_leases.append(lease.id)

    running = store.all("SELECT * FROM operations WHERE state = 'running' ORDER BY id")
    for operation in running:
        with store.tx(immediate=True):
            current = store.one(
                "SELECT * FROM operations WHERE id = ?", (operation["id"],)
            )
            if current is None or current["state"] != "running":
                continue
            lease_row = (
                store.one(
                    "SELECT * FROM resource_leases WHERE id = ?", (current["lease_id"],)
                )
                if current["lease_id"] is not None
                else None
            )
            unfenced = (
                lease_row is None
                or lease_row["status"] != "active"
                or int(lease_row["generation"]) != int(current["lease_generation"] or 0)
                or parse_time(lease_row["expires_at"]) <= store.now()
            )
            if unfenced:
                mark_operation_unknown(
                    store,
                    str(current["id"]),
                    "running operation lost its active lease during recovery",
                    actor=actor,
                )
                report.unknown_operations.append(str(current["id"]))

    report.pending_reconciliations = int(
        store.scalar(
            "SELECT COUNT(*) FROM reconciliation_items WHERE resolved_at IS NULL"
        )
        or 0
    )
    for attempt in store.all(
        "SELECT * FROM execution_attempts WHERE status = 'running' ORDER BY number, id"
    ):
        with store.tx(immediate=True):
            current = store.one(
                "SELECT * FROM execution_attempts WHERE id = ?", (attempt["id"],)
            )
            if current is None or current["status"] != "running":
                continue
            lease_row = (
                store.one(
                    "SELECT * FROM resource_leases WHERE id = ?", (current["lease_id"],)
                )
                if current["lease_id"] is not None
                else None
            )
            unfenced = (
                lease_row is None
                or lease_row["status"] != "active"
                or parse_time(lease_row["expires_at"]) <= store.now()
            )
            if unfenced:
                store.execute(
                    """
                    UPDATE execution_attempts
                       SET status = 'interrupted', finished_at = ?,
                           notes = COALESCE(notes, 'lease lost during recovery')
                     WHERE id = ? AND status = 'running'
                    """,
                    (store.now_text(), current["id"]),
                )
                record_event(
                    store,
                    "task",
                    str(current["task_id"]),
                    "task.attempt_interrupted",
                    task_id=str(current["task_id"]),
                    payload={"attempt_id": str(current["id"])},
                    actor=actor,
                )
                report.interrupted_attempts.append(str(current["id"]))
    return report
