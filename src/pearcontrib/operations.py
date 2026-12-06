"""Durable external-operation intent, idempotency, and reconciliation."""

from __future__ import annotations

from typing import Any

from .admission import admit_work
from .authorization import Authorizer, Authorization
from .db import Store
from .errors import (
    BudgetExceeded,
    ConflictError,
    IdempotencyConflict,
    LeaseError,
    NotFoundError,
    OperationError,
    StaleLease,
    UnknownOperationError,
    ValidationError,
)
from .events import record_event
from .ids import canonical_json, new_id, payload_hash
from .leases import LeaseRef, validate_lease
from .tasks import get_task
from .util import require_text


def _auth_target(target: str) -> dict[str, str]:
    return {"target": target}


def get_operation(store: Store, operation_id: str):
    row = store.one("SELECT * FROM operations WHERE id = ?", (operation_id,))
    if row is None:
        raise NotFoundError(f"operation not found: {operation_id}")
    return row


def prepare_operation(
    store: Store,
    authorizer: Authorizer,
    *,
    identity: str,
    task_id: str,
    action: str,
    target: str,
    payload: dict[str, Any],
    idempotency_key: str,
    lease: LeaseRef,
    plan_id: str | None = None,
    subject_fingerprint: str | None = None,
    max_attempts: int = 3,
    actor: str = "engine",
) -> str:
    """Persist intent and authorization before any remote effect."""
    idempotency_key = require_text(idempotency_key, "idempotency_key")
    target = require_text(target, "target")
    if action == "read":
        raise ValidationError("read actions do not need durable remote operations")
    if max_attempts <= 0:
        raise ValidationError("max_attempts must be positive")
    task = get_task(store, task_id)
    digest = payload_hash(payload)
    existing = store.one(
        "SELECT * FROM operations WHERE idempotency_key = ?", (idempotency_key,)
    )
    if existing is not None:
        if (
            existing["action"] != action
            or existing["target"] != target
            or existing["payload_hash"] != digest
            or existing["task_id"] != task_id
        ):
            raise IdempotencyConflict(
                "idempotency key was already used for a different action, target, or payload"
            )
        return str(existing["id"])
    if task["stage"] == "archived":
        raise ValidationError("cannot prepare a remote operation for an archived task")
    if lease.resource != f"task:{task_id}":
        raise LeaseError(
            f"operation lease covers {lease.resource}, not task:{task_id}"
        )
    validate_lease(store, lease)
    if plan_id is None:
        current = store.one(
            "SELECT id FROM plans WHERE task_id = ? AND status = 'accepted'", (task_id,)
        )
        plan_id = str(current["id"]) if current is not None else None
    authorization = authorizer.require(
        identity=identity,
        action=action,
        repository_id=str(task["repository_id"]),
        task_id=task_id,
        plan_id=plan_id,
        subject_fingerprint=subject_fingerprint,
        target=_auth_target(target),
    )
    if authorization.grant_id is None:
        raise OperationError("remote operations require an explicit grant")
    operation_id = new_id("op")
    now = store.now_text()
    with store.tx(immediate=True):
        racing = store.one(
            "SELECT * FROM operations WHERE idempotency_key = ?", (idempotency_key,)
        )
        if racing is not None:
            if (
                racing["action"] != action
                or racing["target"] != target
                or racing["payload_hash"] != digest
                or racing["task_id"] != task_id
            ):
                raise IdempotencyConflict(
                    "idempotency key was already used for a different operation"
                )
            return str(racing["id"])
        store.execute(
            """
            INSERT INTO operations(id, task_id, plan_id, action, target, payload_json,
                                   payload_hash, idempotency_key, state,
                                   authorization_id, lease_id, lease_generation,
                                   subject_fingerprint, attempts, max_attempts,
                                   prepared_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                operation_id,
                task_id,
                plan_id,
                action,
                target,
                canonical_json(payload),
                digest,
                idempotency_key,
                authorization.grant_id,
                lease.lease_id,
                lease.generation,
                subject_fingerprint,
                max_attempts,
                now,
                now,
            ),
        )
        record_event(
            store,
            "operation",
            operation_id,
            "operation.prepared",
            task_id=task_id,
            payload={
                "action": action,
                "target": target,
                "idempotency_key": idempotency_key,
                "authorization_id": authorization.grant_id,
            },
            actor=actor,
        )
    return operation_id


def _require_current_fence(operation, lease: LeaseRef) -> None:
    if (
        operation["lease_id"] != lease.lease_id
        or int(operation["lease_generation"] or 0) != lease.generation
    ):
        raise StaleLease("operation is fenced to a different lease generation")


def _require_operation_authorization(
    store: Store,
    authorizer: Authorizer,
    identity: str,
    operation,
) -> Authorization:
    task = get_task(store, str(operation["task_id"]))
    return authorizer.require(
        identity=identity,
        action=str(operation["action"]),
        repository_id=str(task["repository_id"]),
        task_id=str(operation["task_id"]),
        plan_id=operation["plan_id"],
        subject_fingerprint=operation["subject_fingerprint"],
        target=_auth_target(str(operation["target"])),
        grant_id=operation["authorization_id"],
    )


def start_operation(
    store: Store,
    authorizer: Authorizer,
    operation_id: str,
    *,
    identity: str,
    lease: LeaseRef,
    actor: str = "engine",
) -> None:
    """Fence and reauthorize before invoking the remote effect."""
    with store.tx(immediate=True):
        operation = get_operation(store, operation_id)
        state = str(operation["state"])
        if state == "unknown":
            raise UnknownOperationError(
                "operation has unknown remote effect; reconcile it before any retry"
            )
        if state == "running":
            raise ConflictError("operation is already running")
        if state in ("succeeded", "reconciled"):
            raise ConflictError(f"operation is terminal: {state}")
        if state not in ("prepared", "failed"):
            raise OperationError(f"operation cannot start from state {state}")
        if int(operation["attempts"]) >= int(operation["max_attempts"]):
            raise BudgetExceeded(
                f"operation exhausted {operation['max_attempts']} attempts"
            )
        task = get_task(store, str(operation["task_id"]))
        if task["stage"] == "archived":
            raise OperationError("cannot start an operation for an archived task")
        # Atomic admission rechecks the fence, expiry, ownership, task/resource
        # consistency, and durable reconciliation under the writer lock.
        admit_work(store, lease, str(operation["task_id"]))
        _require_operation_authorization(store, authorizer, identity, operation)
        now = store.now_text()
        store.execute(
            """
            UPDATE operations
               SET state = 'running', attempts = attempts + 1, started_at = ?,
                   updated_at = ?, lease_id = ?, lease_generation = ?,
                   error = NULL, unknown_reason = NULL
             WHERE id = ?
            """,
            (now, now, lease.lease_id, lease.generation, operation_id),
        )
        record_event(
            store,
            "operation",
            operation_id,
            "operation.started",
            task_id=str(operation["task_id"]),
            payload={"attempt": int(operation["attempts"]) + 1},
            actor=actor,
        )


def complete_operation(
    store: Store,
    authorizer: Authorizer,
    operation_id: str,
    *,
    identity: str,
    lease: LeaseRef,
    receipt: dict[str, Any],
    actor: str = "engine",
) -> None:
    """Record a successful remote receipt only under the current fence and grant."""
    with store.tx(immediate=True):
        operation = get_operation(store, operation_id)
        if operation["state"] != "running":
            raise OperationError("only running operations can receive a result")
        _require_current_fence(operation, lease)
        validate_lease(store, lease)
        _require_operation_authorization(store, authorizer, identity, operation)
        now = store.now_text()
        store.execute(
            """
            UPDATE operations
               SET state = 'succeeded', finished_at = ?, updated_at = ?,
                   receipt_json = ?, error = NULL
             WHERE id = ? AND state = 'running'
            """,
            (now, now, canonical_json(receipt), operation_id),
        )
        record_event(
            store,
            "operation",
            operation_id,
            "operation.succeeded",
            task_id=str(operation["task_id"]),
            payload={"receipt": receipt},
            actor=actor,
        )


def fail_operation(
    store: Store,
    operation_id: str,
    *,
    lease: LeaseRef,
    error: str,
    actor: str = "engine",
) -> None:
    with store.tx(immediate=True):
        operation = get_operation(store, operation_id)
        if operation["state"] != "running":
            raise OperationError("only running operations can fail")
        _require_current_fence(operation, lease)
        validate_lease(store, lease)
        now = store.now_text()
        store.execute(
            """
            UPDATE operations
               SET state = 'failed', finished_at = ?, updated_at = ?, error = ?
             WHERE id = ? AND state = 'running'
            """,
            (now, now, require_text(error, "error"), operation_id),
        )
        record_event(
            store,
            "operation",
            operation_id,
            "operation.failed",
            task_id=str(operation["task_id"]),
            payload={"error": error},
            actor=actor,
        )
