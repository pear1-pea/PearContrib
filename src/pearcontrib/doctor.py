"""Local integrity and health diagnostics."""

from __future__ import annotations

from typing import Any

from . import schema
from .artifacts import ArtifactStore
from .db import Store
from .ids import parse_time


def _integrity_rows(store: Store, pragma: str) -> list[str]:
    return [str(row[0]) for row in store.all(f"PRAGMA {pragma}")]


def run_doctor(store: Store, artifacts: ArtifactStore) -> dict[str, Any]:
    """Check storage, schema, event immutability, artifacts, and pending work."""
    problems: list[str] = []
    warnings: list[str] = []
    version = store.scalar("SELECT value FROM meta WHERE key = 'schema_version'")
    try:
        version_int = int(version)
    except (TypeError, ValueError):
        version_int = -1
        problems.append("missing or invalid schema_version")
    if version_int > schema.SCHEMA_VERSION:
        problems.append(
            f"schema version {version_int} is newer than supported {schema.SCHEMA_VERSION}"
        )
    elif version_int < schema.SCHEMA_VERSION:
        problems.append(
            f"schema version {version_int} is older than supported {schema.SCHEMA_VERSION}"
        )
    integrity = _integrity_rows(store, "integrity_check")
    if integrity != ["ok"]:
        problems.extend(f"integrity: {item}" for item in integrity)
    foreign_key_errors = store.all("PRAGMA foreign_key_check")
    if foreign_key_errors:
        problems.append(f"foreign key violations: {len(foreign_key_errors)}")

    triggers = {
        str(row["name"])
        for row in store.all(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'events'"
        )
    }
    if not {"events_no_update", "events_no_delete"}.issubset(triggers):
        problems.append("append-only event triggers are missing")

    tasks = store.all("SELECT * FROM tasks")
    for task in tasks:
        if task["stage"] == "archived":
            if task["outcome"] is None:
                problems.append(f"archived task without outcome: {task['id']}")
            if task["execution_status"] not in ("completed", "cancelled"):
                problems.append(f"archived task with nonterminal status: {task['id']}")
        else:
            if task["outcome"] is not None:
                problems.append(f"nonterminal task with outcome: {task['id']}")
            if not (
                task["next_action"]
                or task["blocked_reason"]
                or task["waiting_reason"]
            ):
                problems.append(f"nonterminal task without next action/reason: {task['id']}")
        if task["execution_status"] == "blocked" and not task["blocked_reason"]:
            problems.append(f"blocked task without reason: {task['id']}")
        if task["execution_status"] == "waiting" and not task["waiting_reason"]:
            problems.append(f"waiting task without reason: {task['id']}")

    artifact_report = artifacts.verify_all()
    if not artifact_report["ok"]:
        problems.append(
            f"artifact integrity: {len(artifact_report['missing'])} missing, "
            f"{len(artifact_report['corrupt'])} corrupt"
        )
    if artifact_report.get("path_errors"):
        problems.append(
            f"artifact path errors: {len(artifact_report['path_errors'])}"
        )

    unknown_operations = int(
        store.scalar("SELECT COUNT(*) FROM operations WHERE state = 'unknown'") or 0
    )
    pending_reconciliation = int(
        store.scalar(
            "SELECT COUNT(*) FROM reconciliation_items WHERE resolved_at IS NULL"
        )
        or 0
    )
    if unknown_operations:
        warnings.append(f"{unknown_operations} operation(s) need reconciliation")
    if pending_reconciliation:
        warnings.append(f"{pending_reconciliation} reconciliation item(s) pending")

    expired_active = store.all(
        "SELECT id, resource, expires_at FROM resource_leases WHERE status = 'active'"
    )
    expired_count = 0
    now = store.now()
    for lease in expired_active:
        if parse_time(lease["expires_at"]) <= now:
            expired_count += 1
    if expired_count:
        warnings.append(f"{expired_count} active lease(s) are expired; run recovery")
    return {
        "ok": not problems,
        "problems": problems,
        "warnings": warnings,
        "schema_version": version_int,
        "supported_schema_version": schema.SCHEMA_VERSION,
        "integrity_check": integrity,
        "foreign_key_errors": len(foreign_key_errors),
        "artifacts": artifact_report,
        "event_count": int(store.scalar("SELECT COUNT(*) FROM events") or 0),
        "pending_operations": unknown_operations,
        "pending_reconciliations": pending_reconciliation,
    }


def assert_healthy(store: Store, artifacts: ArtifactStore) -> dict[str, Any]:
    report = run_doctor(store, artifacts)
    if not report["ok"]:
        raise RuntimeError("PearContrib state failed doctor checks: " + "; ".join(report["problems"]))
    return report
