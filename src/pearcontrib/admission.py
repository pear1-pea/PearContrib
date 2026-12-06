"""Durable admission gates for work and effects.

An expired lease is not proof that its previous owner stopped. This module
queries unresolved reconciliation records and blocks actual work admission
while any relevant resource remains unconfirmed. Only an explicit
confirmation with evidence resolves a lease-owner item.

Callers that perform admission as part of a larger state change must invoke
these functions while already inside ``Store.tx(immediate=True)`` so the lease
fence, expiry, pending reconciliation, and admission decision share one writer
lock.
"""

from __future__ import annotations

import json
from typing import Iterable

from .db import Store
from .errors import LeaseError, ReconciliationRequired
from .events import record_event
from .ids import canonical_json, parse_time
from .leases import LeaseRef, get_lease, record_reconciliation, validate_lease
from .util import require_text

HEAVY_RESOURCE = "heavy-worker"


def task_resource(task_id: str) -> str:
    return f"task:{task_id}"


def unresolved_lease_reconciliations(store: Store, resources: Iterable[str]) -> list:
    """Return unresolved lease-reconciliation items scoped to resources."""
    resource_list = sorted(set(resources))
    if not resource_list:
        return []
    placeholders = ",".join("?" for _ in resource_list)
    return store.all(
        f"""
        SELECT ri.*, l.resource AS resource, l.owner AS previous_owner,
               l.generation AS previous_generation
          FROM reconciliation_items ri
          JOIN resource_leases l ON l.id = ri.reference_id
         WHERE ri.kind = 'lease'
           AND ri.resolved_at IS NULL
           AND l.resource IN ({placeholders})
         ORDER BY ri.created_at, ri.id
        """,
        resource_list,
    )


def expired_active_leases(store: Store, resources: Iterable[str]) -> list:
    """Return still-active leases whose expiry has passed (pre-recovery)."""
    resource_list = sorted(set(resources))
    if not resource_list:
        return []
    placeholders = ",".join("?" for _ in resource_list)
    rows = store.all(
        f"""
        SELECT * FROM resource_leases
         WHERE status = 'active' AND resource IN ({placeholders})
        """,
        resource_list,
    )
    now = store.now()
    return [row for row in rows if parse_time(row["expires_at"]) <= now]


def require_no_pending_reconciliation(store: Store, resources: Iterable[str]) -> None:
    pending = unresolved_lease_reconciliations(store, resources)
    if pending:
        first = pending[0]
        raise ReconciliationRequired(
            "work admission blocked: previous owner of "
            f"{first['resource']} (lease {first['reference_id']}) has not been "
            "confirmed stopped"
        )


def admit_task_lease(store: Store, lease: LeaseRef, task_id: str) -> None:
    """Validate task-resource exclusivity and unresolved ownership.

    Must be called under the writer lock for atomic admission.
    """
    expected = task_resource(task_id)
    if lease.resource != expected:
        raise LeaseError(
            f"lease {lease.lease_id} covers {lease.resource}, not {expected}"
        )
    validate_lease(store, lease)
    require_no_pending_reconciliation(store, [expected])


def admit_work(store: Store, lease: LeaseRef, task_id: str) -> None:
    """Admit work only for a task lease paired with a live same-owner heavy lease.

    Must be called under the writer lock for atomic admission. The heavy worker
    is shared across tasks, so an unresolved heavy-worker owner blocks all work
    admission; an unresolved task slot blocks only that task.
    """
    expected = task_resource(task_id)
    if lease.resource != expected:
        raise LeaseError(
            f"lease {lease.lease_id} covers {lease.resource}, not the task resource "
            f"{expected}"
        )
    task_lease = validate_lease(store, lease)
    require_no_pending_reconciliation(store, [expected, HEAVY_RESOURCE])
    heavy = store.one(
        "SELECT * FROM resource_leases WHERE resource = ? AND status = 'active'",
        (HEAVY_RESOURCE,),
    )
    if heavy is None:
        raise LeaseError("work admission requires an active heavy-worker lease")
    if heavy["owner"] != task_lease.owner:
        raise LeaseError(
            "work admission requires the heavy-worker and task leases to have "
            "the same owner"
        )
    validate_lease(
        store,
        LeaseRef(str(heavy["id"]), HEAVY_RESOURCE, int(heavy["generation"])),
    )


def confirm_lease_stopped(
    store: Store,
    lease_id: str,
    *,
    confirmed_by: str,
    evidence: str,
    note: str | None = None,
    actor: str | None = None,
) -> int:
    """Explicitly confirm a previous lease owner stopped, resolving its items.

    This is the only API that resolves lease reconciliation. It is intentionally
    separate from acquisition: lease expiry and reacquisition never resolve an
    item automatically.
    """
    confirmed_by = require_text(confirmed_by, "confirmed_by")
    evidence = require_text(evidence, "evidence")
    with store.tx(immediate=True):
        lease = get_lease(store, lease_id)
        already_confirmed = store.one(
            """
            SELECT 1 FROM reconciliation_items
             WHERE kind = 'lease' AND reference_id = ?
               AND resolved_at IS NOT NULL AND resolution = 'confirmed_stopped'
             LIMIT 1
            """,
            (lease_id,),
        )
        if already_confirmed is not None:
            return 0
        now = store.now()
        now_text = store.now_text()
        lease_status = str(lease["status"])
        if lease_status == "active":
            if parse_time(lease["expires_at"]) > now:
                raise LeaseError(
                    "cannot confirm a live lease as stopped; wait for expiry or release"
                )
            store.execute(
                "UPDATE resource_leases SET status = 'expired', released_at = ? "
                "WHERE id = ? AND status = 'active'",
                (now_text, lease_id),
            )
            lease_status = "expired"
            record_event(
                store,
                "lease",
                lease_id,
                "lease.expired_for_confirmation",
                payload={
                    "resource": str(lease["resource"]),
                    "owner": str(lease["owner"]),
                },
            )
        items = store.all(
            """
            SELECT * FROM reconciliation_items
             WHERE kind = 'lease' AND reference_id = ? AND resolved_at IS NULL
             ORDER BY created_at, id
            """,
            (lease_id,),
        )
        if not items:
            if lease_status != "expired":
                return 0
            # Confirmation may precede recovery/reacquisition. Persist a
            # resolved audit item so a later acquisition cannot resurrect it.
            record_reconciliation(
                store,
                "lease",
                lease_id,
                "lease expired and explicitly confirmed stopped",
            )
            items = store.all(
                """
                SELECT * FROM reconciliation_items
                 WHERE kind = 'lease' AND reference_id = ? AND resolved_at IS NULL
                 ORDER BY created_at, id
                """,
                (lease_id,),
            )
        for item in items:
            try:
                metadata = json.loads(item["metadata_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            metadata.update(
                {
                    "confirmed_by": confirmed_by,
                    "evidence": evidence,
                    "resource": str(lease["resource"]),
                    "previous_owner": str(lease["owner"]),
                    "previous_generation": int(lease["generation"]),
                }
            )
            if note:
                metadata["note"] = note
            store.execute(
                """
                UPDATE reconciliation_items
                   SET resolved_at = ?, resolution = ?, metadata_json = ?
                 WHERE id = ? AND resolved_at IS NULL
                """,
                (
                    now_text,
                    "confirmed_stopped",
                    canonical_json(metadata),
                    item["id"],
                ),
            )
            record_event(
                store,
                "reconciliation",
                str(item["id"]),
                "reconciliation.confirmed",
                payload={
                    "lease_id": lease_id,
                    "resource": str(lease["resource"]),
                    "confirmed_by": confirmed_by,
                    "evidence": evidence,
                    "note": note,
                },
                actor=actor or confirmed_by,
            )
        return len(items)


def pending_reconciliations(store: Store) -> list:
    return store.all(
        "SELECT * FROM reconciliation_items WHERE resolved_at IS NULL ORDER BY created_at, id"
    )

