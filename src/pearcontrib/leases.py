"""Fenced resource leases and durable reconciliation markers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from .db import Store
from .errors import LeaseConflict, LeaseExpired, NotFoundError, StaleLease, ValidationError
from .events import record_event
from .ids import canonical_json, format_time, new_id, parse_time
from .util import require_text


@dataclass(frozen=True)
class LeaseRef:
    lease_id: str
    resource: str
    generation: int


@dataclass(frozen=True)
class Lease:
    id: str
    resource: str
    owner: str
    generation: int
    acquired_at: str
    heartbeat_at: str
    expires_at: str
    previous_lease_id: str | None
    reconciliation_required: bool

    @property
    def ref(self) -> LeaseRef:
        return LeaseRef(self.id, self.resource, self.generation)


def _as_lease(row, *, reconciliation_required: bool = False) -> Lease:
    return Lease(
        id=str(row["id"]),
        resource=str(row["resource"]),
        owner=str(row["owner"]),
        generation=int(row["generation"]),
        acquired_at=str(row["acquired_at"]),
        heartbeat_at=str(row["heartbeat_at"]),
        expires_at=str(row["expires_at"]),
        previous_lease_id=row["previous_lease_id"],
        reconciliation_required=reconciliation_required,
    )


def ensure_resource(store: Store, name: str, description: str | None = None) -> None:
    name = require_text(name, "resource")
    with store.tx(immediate=True):
        store.execute(
            "INSERT OR IGNORE INTO resources(name, description) VALUES (?, ?)",
            (name, description),
        )


def record_reconciliation(
    store: Store, kind: str, reference_id: str, reason: str
) -> str:
    existing = store.one(
        """
        SELECT id FROM reconciliation_items
         WHERE kind = ? AND reference_id = ? AND resolved_at IS NULL
         ORDER BY created_at LIMIT 1
        """,
        (kind, reference_id),
    )
    if existing is not None:
        return str(existing["id"])
    item_id = new_id("recon")
    store.execute(
        """
        INSERT INTO reconciliation_items(id, kind, reference_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (item_id, kind, reference_id, reason, store.now_text()),
    )
    return item_id


def acquire(
    store: Store,
    resource: str,
    owner: str,
    ttl_seconds: int,
    *,
    metadata: dict[str, Any] | None = None,
) -> Lease:
    """Atomically acquire one serialized resource slot."""
    owner = require_text(owner, "owner")
    if ttl_seconds <= 0:
        raise ValidationError("lease ttl_seconds must be positive")
    with store.tx(immediate=True):
        resource_row = store.one("SELECT * FROM resources WHERE name = ?", (resource,))
        if resource_row is None:
            raise NotFoundError(f"resource not registered: {resource}")
        now = store.now()
        now_text = store.now_text()
        active = store.one(
            "SELECT * FROM resource_leases WHERE resource = ? AND status = 'active'",
            (resource,),
        )
        previous = None
        if active is not None:
            if parse_time(active["expires_at"]) > now:
                raise LeaseConflict(
                    f"resource {resource!r} is held by {active['owner']!r}"
                )
            previous = active
            store.execute(
                "UPDATE resource_leases SET status = 'expired', released_at = ? WHERE id = ?",
                (now_text, active["id"]),
            )
            record_reconciliation(
                store,
                "lease",
                str(active["id"]),
                "lease expired without an acknowledged release",
            )
            record_event(
                store,
                "lease",
                str(active["id"]),
                "lease.expired",
                payload={"resource": resource, "owner": active["owner"]},
            )
        generation = int(
            store.scalar(
                "SELECT COALESCE(MAX(generation), 0) + 1 FROM resource_leases WHERE resource = ?",
                (resource,),
            )
        )
        lease_id = new_id("lease")
        expires_at = store.now() + timedelta(seconds=ttl_seconds)
        store.execute(
            """
            INSERT INTO resource_leases(id, resource, owner, generation, acquired_at,
                                        heartbeat_at, expires_at, status,
                                        previous_lease_id, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                lease_id,
                resource,
                owner,
                generation,
                now_text,
                now_text,
                format_time(expires_at),
                str(previous["id"]) if previous is not None else None,
                canonical_json(metadata or {}),
            ),
        )
        record_event(
            store,
            "lease",
            lease_id,
            "lease.acquired",
            payload={
                "resource": resource,
                "owner": owner,
                "generation": generation,
                "replaced_expired_lease": previous["id"] if previous is not None else None,
            },
        )
        lease = Lease(
            lease_id,
            resource,
            owner,
            generation,
            now_text,
            now_text,
            format_time(expires_at),
            str(previous["id"]) if previous is not None else None,
            previous is not None,
        )
        return lease


def acquire_many(
    store: Store,
    resources: list[str],
    owner: str,
    ttl_seconds: int,
    *,
    metadata: dict[str, Any] | None = None,
) -> list[Lease]:
    """Acquire several resources atomically in a deterministic order."""
    ordered = sorted(set(resources))
    with store.tx(immediate=True):
        leases: list[Lease] = []
        for resource in ordered:
            ensure_resource(store, resource)
            leases.append(acquire(store, resource, owner, ttl_seconds, metadata=metadata))
        return leases


def acquire_work_leases(
    store: Store, task_id: str, owner: str, ttl_seconds: int
) -> list[Lease]:
    """Acquire the single heavy worker and this task's exclusive slot."""
    return acquire_many(
        store,
        ["heavy-worker", f"task:{task_id}"],
        owner,
        ttl_seconds,
        metadata={"task_id": task_id},
    )


def get_lease(store: Store, lease_id: str):
    row = store.one("SELECT * FROM resource_leases WHERE id = ?", (lease_id,))
    if row is None:
        raise NotFoundError(f"lease not found: {lease_id}")
    return row


def validate_lease(store: Store, ref: LeaseRef) -> Lease:
    """Reject released, expired, or stale-generation leases."""
    row = store.one("SELECT * FROM resource_leases WHERE id = ?", (ref.lease_id,))
    if row is None:
        raise StaleLease(f"lease not found: {ref.lease_id}")
    if row["resource"] != ref.resource or int(row["generation"]) != ref.generation:
        raise StaleLease(
            f"lease {ref.lease_id} generation {ref.generation} is not the active generation"
        )
    if row["status"] != "active":
        if row["status"] == "expired":
            raise LeaseExpired(
                f"lease {ref.lease_id} expired; run recovery/reconciliation before reuse"
            )
        raise StaleLease(f"lease {ref.lease_id} is {row['status']}, not active")
    if parse_time(row["expires_at"]) <= store.now():
        raise LeaseExpired(
            f"lease {ref.lease_id} expired; run recovery/reconciliation before reuse"
        )
    return _as_lease(row)


def heartbeat(store: Store, ref: LeaseRef, ttl_seconds: int) -> Lease:
    if ttl_seconds <= 0:
        raise ValidationError("lease ttl_seconds must be positive")
    with store.tx(immediate=True):
        current = validate_lease(store, ref)
        now = store.now()
        expires_at = now + timedelta(seconds=ttl_seconds)
        store.execute(
            """
            UPDATE resource_leases
               SET heartbeat_at = ?, expires_at = ?
             WHERE id = ? AND generation = ? AND status = 'active'
            """,
            (format_time(now), format_time(expires_at), ref.lease_id, ref.generation),
        )
        record_event(
            store,
            "lease",
            ref.lease_id,
            "lease.heartbeat",
            payload={"expires_at": format_time(expires_at)},
        )
        return Lease(
            current.id,
            current.resource,
            current.owner,
            current.generation,
            current.acquired_at,
            format_time(now),
            format_time(expires_at),
            current.previous_lease_id,
            False,
        )


def release(store: Store, ref: LeaseRef) -> None:
    with store.tx(immediate=True):
        validate_lease(store, ref)
        store.execute(
            """
            UPDATE resource_leases
               SET status = 'released', released_at = ?
             WHERE id = ? AND generation = ? AND status = 'active'
            """,
            (store.now_text(), ref.lease_id, ref.generation),
        )
        record_event(
            store,
            "lease",
            ref.lease_id,
            "lease.released",
            payload={"resource": ref.resource, "generation": ref.generation},
        )


def expire_due(store: Store) -> list[Lease]:
    """Mark active leases whose expiry passed and require reconciliation."""
    expired: list[Lease] = []
    now = store.now()
    with store.tx(immediate=True):
        rows = store.all("SELECT * FROM resource_leases WHERE status = 'active'")
        for row in rows:
            if parse_time(row["expires_at"]) > now:
                continue
            store.execute(
                "UPDATE resource_leases SET status = 'expired', released_at = ? WHERE id = ?",
                (store.now_text(), row["id"]),
            )
            record_reconciliation(
                store,
                "lease",
                str(row["id"]),
                "lease expired during recovery",
            )
            record_event(
                store,
                "lease",
                str(row["id"]),
                "lease.expired",
                payload={"resource": row["resource"], "owner": row["owner"]},
            )
            expired.append(_as_lease(row))
    return expired


def resolve_reconciliation(
    store: Store, item_id: str, resolution: str, *, actor: str = "engine"
) -> None:
    """Resolve a non-lease item; lease items require explicit confirmation."""
    with store.tx(immediate=True):
        item = store.one("SELECT * FROM reconciliation_items WHERE id = ?", (item_id,))
        if item is None:
            raise NotFoundError(f"reconciliation item not found: {item_id}")
        if item["resolved_at"] is not None:
            return
        if item["kind"] == "lease":
            raise ValidationError(
                "lease reconciliation requires admission.confirm_lease_stopped "
                "with explicit confirmed_by and evidence"
            )
        store.execute(
            """
            UPDATE reconciliation_items
               SET resolved_at = ?, resolution = ?
             WHERE id = ? AND resolved_at IS NULL
            """,
            (store.now_text(), require_text(resolution, "resolution"), item_id),
        )
        record_event(
            store,
            "reconciliation",
            item_id,
            "reconciliation.resolved",
            payload={"resolution": resolution},
            actor=actor,
        )


def release_task_work_leases(store: Store, task_id: str, *, actor: str = "engine") -> list[str]:
    """Release the active task slot and a same-owner heavy slot, if present."""
    task_lease = store.one(
        "SELECT * FROM resource_leases WHERE resource = ? AND status = 'active'",
        (f"task:{task_id}",),
    )
    if task_lease is None:
        return []
    released = []
    with store.tx(immediate=True):
        heavy = store.one(
            "SELECT * FROM resource_leases WHERE resource = 'heavy-worker' AND status = 'active'"
        )
        candidates = [
            LeaseRef(
                str(task_lease["id"]),
                str(task_lease["resource"]),
                int(task_lease["generation"]),
            )
        ]
        if heavy is not None and heavy["owner"] == task_lease["owner"]:
            candidates.append(
                LeaseRef(
                    str(heavy["id"]),
                    str(heavy["resource"]),
                    int(heavy["generation"]),
                )
            )
        for ref in candidates:
            try:
                release(store, ref)
                released.append(ref.lease_id)
            except LeaseError:
                continue
        record_event(
            store,
            "task",
            task_id,
            "task.work_leases_released",
            task_id=task_id,
            payload={"released": released},
            actor=actor,
        )
    return released

