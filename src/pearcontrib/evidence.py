"""Evidence, observations, and command-backed checks."""

from __future__ import annotations

from typing import Any, Iterable

from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .ids import canonical_json, new_id, parse_time
from .util import require_text, require_text_sequence

EVIDENCE_KINDS = ("observation", "conclusion", "unknown")
CATEGORIES = ("dedup", "policy", "environment", "reproduction", "review", "other")
CHECK_STATUSES = (
    "not_run",
    "running",
    "passed",
    "failed",
    "blocked",
    "stale",
    "not_applicable",
)
CHECK_EXPECTATIONS = ("pass", "fail", "record")


def get_task_row(store: Store, task_id: str):
    row = store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if row is None:
        raise NotFoundError(f"task not found: {task_id}")
    return row


def _validate_plan(store: Store, task_id: str, plan_id: str | None) -> None:
    if plan_id is None:
        return
    plan = store.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if plan is None or plan["task_id"] != task_id:
        raise ValidationError("evidence plan does not belong to the task")


def record_evidence(
    store: Store,
    *,
    task_id: str,
    kind: str,
    statement: str,
    source: str,
    snapshot: str | None = None,
    category: str | None = None,
    plan_id: str | None = None,
    subject_fingerprint: str | None = None,
    observed_at: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor: str = "engine",
) -> str:
    """Record an observation, conclusion, or unknown with its snapshot context."""
    if kind not in EVIDENCE_KINDS:
        raise ValidationError(f"invalid evidence kind: {kind}")
    if category is not None and category not in CATEGORIES:
        raise ValidationError(f"invalid evidence category: {category}")
    statement = require_text(statement, "statement")
    source = require_text(source, "source")
    get_task_row(store, task_id)
    _validate_plan(store, task_id, plan_id)
    evidence_id = new_id("ev")
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO evidence(id, task_id, plan_id, kind, category, statement,
                                 source, snapshot, subject_fingerprint, observed_at,
                                 current, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                evidence_id,
                task_id,
                plan_id,
                kind,
                category,
                statement,
                source,
                snapshot,
                subject_fingerprint,
                observed_at or store.now_text(),
                canonical_json(metadata or {}),
            ),
        )
        record_event(
            store,
            "evidence",
            evidence_id,
            "evidence.recorded",
            task_id=task_id,
            payload={"kind": kind, "category": category},
            actor=actor,
        )
    return evidence_id


def record_observation(
    store: Store,
    *,
    task_id: str,
    category: str,
    statement: str,
    source: str,
    subject_fingerprint: str | None = None,
    snapshot: str | None = None,
    plan_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor: str = "engine",
) -> str:
    if category not in ("dedup", "policy", "environment", "reproduction", "review"):
        raise ValidationError(f"invalid observation category: {category}")
    return record_evidence(
        store,
        task_id=task_id,
        kind="observation",
        category=category,
        statement=statement,
        source=source,
        snapshot=snapshot,
        subject_fingerprint=subject_fingerprint,
        plan_id=plan_id,
        metadata=metadata,
        actor=actor,
    )


def record_unknown(
    store: Store, *, task_id: str, statement: str, source: str, **kwargs
) -> str:
    return record_evidence(
        store, task_id=task_id, kind="unknown", statement=statement, source=source, **kwargs
    )


def record_conclusion(
    store: Store, *, task_id: str, statement: str, source: str, **kwargs
) -> str:
    return record_evidence(
        store,
        task_id=task_id,
        kind="conclusion",
        statement=statement,
        source=source,
        **kwargs,
    )


def supersede_evidence(store: Store, evidence_id: str, reason: str, *, actor: str = "engine") -> None:
    row = store.one("SELECT * FROM evidence WHERE id = ?", (evidence_id,))
    if row is None:
        raise NotFoundError(f"evidence not found: {evidence_id}")
    with store.tx(immediate=True):
        store.execute(
            """
            UPDATE evidence SET current = 0, superseded_at = ?, supersede_reason = ?
             WHERE id = ? AND current = 1
            """,
            (store.now_text(), require_text(reason, "reason"), evidence_id),
        )
        record_event(
            store,
            "evidence",
            evidence_id,
            "evidence.superseded",
            task_id=str(row["task_id"]),
            payload={"reason": reason},
            actor=actor,
        )


def list_evidence(store: Store, task_id: str, *, current_only: bool = False) -> list:
    if current_only:
        return store.all(
            "SELECT * FROM evidence WHERE task_id = ? AND current = 1 ORDER BY observed_at, id",
            (task_id,),
        )
    return store.all(
        "SELECT * FROM evidence WHERE task_id = ? ORDER BY observed_at, id", (task_id,)
    )


def record_check(
    store: Store,
    *,
    task_id: str,
    name: str,
    kind: str,
    status: str,
    expected: str = "pass",
    commands: Iterable[str] | None = None,
    exit_code: int | None = None,
    log_artifact_id: str | None = None,
    reason: str | None = None,
    plan_id: str | None = None,
    attempt_id: str | None = None,
    subject_fingerprint: str | None = None,
    environment_failure: bool = False,
    started_at: str | None = None,
    finished_at: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor: str = "engine",
) -> str:
    """Record command-backed evidence; prose alone can never satisfy a check."""
    name = require_text(name, "name")
    kind = require_text(kind, "kind")
    if status not in CHECK_STATUSES:
        raise ValidationError(f"invalid check status: {status}")
    if expected not in CHECK_EXPECTATIONS:
        raise ValidationError(f"invalid check expectation: {expected}")
    command_list = require_text_sequence(commands or [], "command")
    if status in ("passed", "failed"):
        if not command_list:
            raise ValidationError("passed/failed checks require recorded commands")
        if exit_code is None:
            raise ValidationError("passed/failed checks require an exit code")
        if not log_artifact_id:
            raise ValidationError("passed/failed checks require a log artifact reference")
        if not subject_fingerprint:
            raise ValidationError("passed/failed checks require a subject fingerprint")
        if store.one("SELECT 1 FROM artifacts WHERE id = ?", (log_artifact_id,)) is None:
            raise ValidationError(f"log artifact not found: {log_artifact_id}")
    if status in ("blocked", "stale", "not_applicable") and not reason:
        raise ValidationError(f"{status} checks require an explicit reason")
    if status == "passed" and exit_code != 0:
        raise ValidationError("passed checks require exit code 0")
    if status == "failed" and exit_code == 0:
        raise ValidationError("failed checks require a non-zero exit code")
    if environment_failure and status not in ("failed", "blocked"):
        raise ValidationError("environment_failure is only valid for failed/blocked checks")
    get_task_row(store, task_id)
    _validate_plan(store, task_id, plan_id)
    if attempt_id is not None:
        attempt = store.one(
            "SELECT task_id FROM execution_attempts WHERE id = ?", (attempt_id,)
        )
        if attempt is None or attempt["task_id"] != task_id:
            raise ValidationError("check attempt does not belong to the task")
    check_id = new_id("check")
    now = store.now_text()
    if status == "running" and started_at is None:
        started_at = now
    if status in ("passed", "failed") and finished_at is None:
        finished_at = now
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO checks(id, task_id, plan_id, attempt_id, name, kind, expected,
                               status, command_json, exit_code, log_artifact_id,
                               environment_failure, status_reason, subject_fingerprint,
                               started_at, finished_at, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                check_id,
                task_id,
                plan_id,
                attempt_id,
                name,
                kind,
                expected,
                status,
                canonical_json(command_list) if command_list else None,
                exit_code,
                log_artifact_id,
                int(bool(environment_failure)),
                reason,
                subject_fingerprint,
                started_at,
                finished_at,
                canonical_json(metadata or {}),
                now,
            ),
        )
        record_event(
            store,
            "check",
            check_id,
            "check.recorded",
            task_id=task_id,
            payload={
                "kind": kind,
                "status": status,
                "expected": expected,
                "environment_failure": bool(environment_failure),
            },
            actor=actor,
        )
    return check_id


def get_check(store: Store, check_id: str):
    row = store.one("SELECT * FROM checks WHERE id = ?", (check_id,))
    if row is None:
        raise NotFoundError(f"check not found: {check_id}")
    return row


def list_checks(store: Store, task_id: str) -> list:
    return store.all(
        "SELECT * FROM checks WHERE task_id = ? ORDER BY created_at, id", (task_id,)
    )


def _check_metadata(check) -> dict:
    import json

    try:
        value = json.loads(check["metadata_json"] or "{}")
    except (TypeError, KeyError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def check_satisfies_expectation(
    check, expected: str | None = None, *, require_target_failure: bool = False
) -> bool:
    """Whether an observed check result meets its declared expectation.

    A failed command only proves an expected failure (bug reproduction) when
    the operator explicitly classified it as a target failure. Bootstrap,
    environment, and unclassified failures never qualify. ``require_target_failure``
    is retained for call-site clarity and cannot loosen this invariant.
    """
    expectation = expected or str(check["expected"])
    status = str(check["status"])
    if require_target_failure and _check_metadata(check).get(
        "failure_class"
    ) != "target_failure":
        return False
    if expectation == "pass":
        return status == "passed" and check["exit_code"] == 0
    if expectation == "fail":
        if _check_metadata(check).get("failure_class") != "target_failure":
            return False
        return (
            status == "failed"
            and check["exit_code"] is not None
            and check["exit_code"] != 0
            and not bool(check["environment_failure"])
        )
    if expectation == "record":
        return status == "passed" and check["exit_code"] == 0
    return False


def current_checks(store: Store, task_id: str, plan_id: str, fingerprint: str) -> list:
    return store.all(
        """
        SELECT *, rowid AS _seq FROM checks
         WHERE task_id = ? AND plan_id = ? AND subject_fingerprint = ?
           AND status IN ('passed','failed')
         ORDER BY created_at, rowid
        """,
        (task_id, plan_id, fingerprint),
    )


def observation_is_fresh(
    observation, fingerprint: str, now, max_age_seconds: int
) -> bool:
    if not observation["current"] or observation["subject_fingerprint"] != fingerprint:
        return False
    age = now - parse_time(observation["observed_at"])
    return age.total_seconds() <= max_age_seconds
