"""Authorized fork creation with durable intent and unknown reconciliation."""

from __future__ import annotations

import json

from . import operation_recovery, operations
from .db import Store
from .errors import AuthorizationError, PublicationBlocked, ValidationError
from .github import GhClient
from .ids import canonical_json, sha256_text
from .leases import LeaseRef
from .repositories import get_repository
from .tasks import get_task


def _fork_key(
    task_id: str, account: str, owner: str, name: str
) -> str:
    return "fork:" + sha256_text(canonical_json({
        "task": task_id,
        "authenticated_owner": account,
        "upstream_owner": owner,
        "upstream_name": name,
    }))


def _split_identity(value) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    parts = value.split("/")
    if len(parts) != 2 or not all(parts) or ".." in parts or "." in parts:
        return None
    return parts[0], parts[1]


def _receipt_identity(operation) -> tuple[str, str] | None:
    """Authenticated owner/name identity recorded in a fork receipt."""
    try:
        receipt = json.loads(operation["receipt_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        receipt = {}
    if not isinstance(receipt, dict):
        return None
    raw_full_name = receipt.get("full_name")
    parsed = _split_identity(raw_full_name)
    if raw_full_name is not None and parsed is None:
        return None
    owner = receipt.get("owner")
    name = receipt.get("name")
    if isinstance(owner, str) and isinstance(name, str) and owner and name:
        identity = (owner, name)
        if parsed is not None and (
            parsed[0].casefold() != owner.casefold()
            or parsed[1].casefold() != name.casefold()
        ):
            return None
        return identity
    return parsed


def _validate_existing_fork_receipt(
    operation, *, account: str, upstream_name: str
) -> dict:
    try:
        receipt = json.loads(operation["receipt_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        receipt = None
    identity = _receipt_identity(operation)
    if identity is None:
        raise PublicationBlocked(
            "existing fork receipt does not identify the authenticated owner; "
            "reconcile it instead of replaying an unknown previous effect"
        )
    if (
        identity[0].casefold() != account.casefold()
        or identity[1].casefold() != upstream_name.casefold()
    ):
        raise PublicationBlocked(
            f"existing fork receipt belongs to {identity[0]}/{identity[1]}, not "
            f"{account}/{upstream_name}; reconcile it instead of reusing it"
        )
    return receipt if isinstance(receipt, dict) else {}


def _require_current_login(gh: GhClient, identity: str) -> str:
    current = gh.current_login()
    if current != identity:
        raise AuthorizationError(
            f"remote identity changed: fork was prepared for {identity!r}, "
            f"gh is authenticated as {current!r}"
        )
    return current


def fork_repository(
    core,
    gh: GhClient,
    *,
    task_id: str,
    identity: str,
    lease: LeaseRef | None = None,
    repository_id: str | None = None,
    owner: str | None = None,
    name: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Create or reconcile the contribution fork without touching remotes locally."""
    store: Store = core.store
    task = get_task(store, task_id)
    task_repository_id = str(task["repository_id"])
    repository = get_repository(store, repository_id or task_repository_id)
    if str(repository["id"]) != task_repository_id:
        raise ValidationError(
            "fork repository override does not match the registered task repository"
        )
    if str(repository["provider"]) != "github":
        raise ValidationError("fork creation requires a registered GitHub repository")
    registered_owner = str(repository["owner"])
    registered_name = str(repository["name"])
    upstream_owner = registered_owner if owner is None else str(owner)
    upstream_name = registered_name if name is None else str(name)
    if (
        upstream_owner.casefold() != registered_owner.casefold()
        or upstream_name.casefold() != registered_name.casefold()
    ):
        raise ValidationError(
            "fork upstream override does not match the registered task repository"
        )
    # Always use the canonical registered coordinates for the remote write.
    upstream_owner = registered_owner
    upstream_name = registered_name
    target = f"{upstream_owner}/{upstream_name}"
    current_login = _require_current_login(gh, identity)
    if dry_run:
        return {
            "dry_run": True,
            "target": target,
            "remote_effect": False,
            "fork": None,
            "identity": current_login,
        }
    if lease is None:
        raise ValidationError("fork creation requires a task lease")
    key = _fork_key(task_id, current_login, upstream_owner, upstream_name)
    payload = {
        "operation": "fork",
        "authenticated_owner": current_login,
        "upstream_owner": upstream_owner,
        "upstream_name": upstream_name,
    }
    # Legacy operations did not key by authenticated account. Reuse only a
    # terminal receipt that proves the same account and fork name; block when a
    # legacy unknown/running record could represent an un-replayed write.
    for legacy in store.all(
        "SELECT * FROM operations WHERE task_id = ? AND action = 'fork' "
        "AND idempotency_key <> ? ORDER BY prepared_at, rowid",
        (task_id, key),
    ):
        legacy_identity = _receipt_identity(legacy)
        same_account = bool(
            legacy_identity
            and legacy_identity[0].casefold() == current_login.casefold()
            and legacy_identity[1].casefold() == upstream_name.casefold()
        )
        if legacy["state"] in ("unknown", "running"):
            raise PublicationBlocked(
                "a legacy fork operation has unknown or running effect and cannot "
                "be replayed safely; reconcile it first"
            )
        if legacy["state"] in ("succeeded", "reconciled") and legacy_identity is None:
            raise PublicationBlocked(
                "a legacy fork operation succeeded without an auditable owner; "
                "reconcile it instead of replaying an unknown previous effect"
            )
        if same_account and legacy["state"] in ("succeeded", "reconciled"):
            receipt = _validate_existing_fork_receipt(
                legacy, account=current_login, upstream_name=upstream_name
            )
            return {
                "operation_id": str(legacy["id"]),
                "fork": receipt,
                "reconciled": legacy["state"] == "reconciled",
            }
    target = f"{current_login}/{upstream_name}"
    operation_id = operations.prepare_operation(
        store,
        core.authorizer,
        identity=identity,
        task_id=task_id,
        action="fork",
        target=target,
        payload=payload,
        idempotency_key=key,
        lease=lease,
        plan_id=None,
        subject_fingerprint=None,
        actor="fork-broker",
    )
    operation = operations.get_operation(store, operation_id)
    if operation["state"] in ("succeeded", "reconciled"):
        receipt = _validate_existing_fork_receipt(
            operation, account=current_login, upstream_name=upstream_name
        )
        return {
            "operation_id": operation_id,
            "fork": receipt,
            "reconciled": operation["state"] == "reconciled",
        }
    if operation["state"] == "unknown":
        raise PublicationBlocked(
            "fork result is unknown; reconcile the operation before retrying"
        )
    operations.start_operation(
        store,
        core.authorizer,
        operation_id,
        identity=identity,
        lease=lease,
        actor="fork-broker",
    )
    try:
        # Recheck the authenticated account immediately before the remote write.
        _require_current_login(gh, identity)
        observed = gh.create_fork(upstream_owner, upstream_name)
    except AuthorizationError:
        operations.fail_operation(
            store,
            operation_id,
            lease=lease,
            error="remote identity changed before the fork write",
            actor="fork-broker",
        )
        raise
    except Exception as exc:
        operation_recovery.mark_operation_unknown(
            store,
            operation_id,
            f"fork result unknown: {exc}",
            actor="fork-broker",
        )
        raise PublicationBlocked(
            "fork creation outcome is unknown; reconcile before retrying"
        ) from exc
    if not isinstance(observed, dict):
        observed = {}
    observed_owner = (observed.get("owner") or {}).get("login")
    observed_name = observed.get("name")
    full_name = observed.get("full_name")
    invalid_reason = None
    if full_name is not None:
        parsed = _split_identity(full_name)
    elif isinstance(observed_owner, str) and isinstance(observed_name, str):
        parsed = _split_identity(f"{observed_owner}/{observed_name}")
    else:
        parsed = None
    if parsed is None:
        invalid_reason = "fork response did not contain a structurally valid identity"
    elif full_name is not None:
        if observed_owner and str(observed_owner).casefold() != parsed[0].casefold():
            invalid_reason = "fork response owner disagrees with full_name"
        elif observed_name and str(observed_name).casefold() != parsed[1].casefold():
            invalid_reason = "fork response name disagrees with full_name"
        elif parsed[0].casefold() != current_login.casefold():
            invalid_reason = "fork owner does not match the authenticated account"
        elif parsed[1].casefold() != upstream_name.casefold():
            invalid_reason = "fork name does not match the registered upstream name"
    elif (
        parsed[0].casefold() != current_login.casefold()
        or parsed[1].casefold() != upstream_name.casefold()
    ):
        invalid_reason = "fork identity does not match the intended destination"
    if invalid_reason is not None:
        operation_recovery.mark_operation_unknown(
            store,
            operation_id,
            invalid_reason,
            actor="fork-broker",
        )
        raise PublicationBlocked(
            "fork response identity is ambiguous or unexpected; reconcile before retrying"
        )
    receipt = {
        "full_name": f"{parsed[0]}/{parsed[1]}",
        "owner": parsed[0],
        "name": parsed[1],
        "clone_url": observed.get("clone_url"),
        "ssh_url": observed.get("ssh_url"),
        "html_url": observed.get("html_url"),
    }
    operations.complete_operation(
        store,
        core.authorizer,
        operation_id,
        identity=identity,
        lease=lease,
        receipt=receipt,
        actor="fork-broker",
    )
    return {
        "operation_id": operation_id,
        "fork": receipt,
        "reconciled": False,
    }
