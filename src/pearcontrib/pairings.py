"""Immutable baseline/result receipt pairing and failure classification."""

from __future__ import annotations

import json
from pathlib import Path

from .db import Store
from .errors import ConflictError, NotFoundError, ValidationError
from .events import record_event
from .ids import canonical_json, new_id, sha256_text

CLASSIFICATIONS = ("target_failure", "bootstrap")
PAIRING_KINDS = {
    "bug": ("baseline", "fixed"),
    "perf": ("benchmark_baseline", "benchmark_result"),
}


def _metadata(row) -> dict:
    try:
        return json.loads(row["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


def _canonical_relative(value: str) -> str | None:
    parts = [part for part in value.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts or parts[0] == "..":
        return "." if not parts else None
    return "/".join(parts)


def _relative_execution_cwd(store: Store, check, metadata: dict) -> str | None:
    """Resolve the test cwd relative to its registered workspace.

    New receipts store this directly. Legacy receipts can still be resolved
    from the absolute cwd and the task's captured workspace paths, so separate
    registered clones/worktrees compare by relative identity, not host paths.
    """
    stored = metadata.get("workspace_relative_cwd")
    if isinstance(stored, str) and stored:
        return _canonical_relative(stored)
    absolute = metadata.get("cwd")
    if not isinstance(absolute, str) or not absolute:
        return None
    try:
        resolved = Path(absolute).expanduser().resolve()
    except OSError:
        return None
    for row in store.all(
        "SELECT path FROM workspaces WHERE task_id = ? ORDER BY created_at DESC",
        (check["task_id"],),
    ):
        try:
            relative = resolved.relative_to(Path(str(row["path"])).expanduser().resolve())
        except (OSError, ValueError):
            continue
        return _canonical_relative(relative.as_posix())
    return None


def classify_check(
    store: Store,
    check_id: str,
    *,
    classification: str,
    rationale: str,
    source: str = "operator",
    actor: str = "engine",
) -> None:
    if classification not in CLASSIFICATIONS:
        raise ValidationError(f"invalid check classification: {classification}")
    if not rationale.strip():
        raise ValidationError("failure classification requires a rationale")
    row = store.one("SELECT * FROM checks WHERE id = ?", (check_id,))
    if row is None:
        raise NotFoundError(f"check not found: {check_id}")
    if str(row["status"]) != "failed":
        raise ValidationError("only failed receipts can be classified")
    if bool(row["environment_failure"]) and classification == "target_failure":
        raise ValidationError("environment/bootstrap failure cannot be a target failure")
    metadata = _metadata(row)
    metadata.update(
        {
            "failure_class": classification,
            "failure_rationale": rationale,
            "failure_source": source,
        }
    )
    with store.tx(immediate=True):
        store.execute(
            "UPDATE checks SET metadata_json = ? WHERE id = ?",
            (canonical_json(metadata), check_id),
        )
        record_event(
            store,
            "check",
            check_id,
            "check.classified",
            task_id=str(row["task_id"]),
            payload={"classification": classification, "source": source},
            actor=actor,
        )


def _check_with_rowid(store: Store, check_id: str):
    return store.one(
        "SELECT *, rowid AS _rowid FROM checks WHERE id = ?", (check_id,)
    )


def _artifact_present(store: Store, artifact_id: str | None) -> bool:
    return bool(artifact_id) and store.one(
        "SELECT 1 FROM artifacts WHERE id = ?", (artifact_id,)
    ) is not None


def pair_check_receipts(
    store: Store,
    *,
    task_id: str,
    baseline_check_id: str,
    result_check_id: str,
    pairing_kind: str,
    created_by: str,
    rationale: str | None = None,
    artifacts=None,
    actor: str = "engine",
) -> str:
    """Link a historical baseline to a result receipt without rewriting either."""
    if pairing_kind not in PAIRING_KINDS:
        raise ValidationError(f"invalid pairing kind: {pairing_kind}")
    if not created_by.strip():
        raise ValidationError("pairing requires a creator identity")
    baseline = _check_with_rowid(store, baseline_check_id)
    result = _check_with_rowid(store, result_check_id)
    if baseline is None or result is None:
        raise NotFoundError("both baseline and result checks must exist")
    if baseline["task_id"] != task_id or result["task_id"] != task_id:
        raise ValidationError("paired checks must belong to the same task")
    if baseline["plan_id"] is None or baseline["plan_id"] != result["plan_id"]:
        raise ValidationError("paired checks must share the accepted plan")
    plan = store.one(
        "SELECT * FROM plans WHERE id = ? AND task_id = ? AND status = 'accepted'",
        (baseline["plan_id"], task_id),
    )
    if plan is None:
        raise ValidationError("pairing requires the currently accepted plan")
    baseline_kind, result_kind = PAIRING_KINDS[pairing_kind]
    if baseline["kind"] != baseline_kind or result["kind"] != result_kind:
        raise ValidationError(
            f"{pairing_kind} pairing requires {baseline_kind!r} and {result_kind!r}"
        )
    if int(baseline["_rowid"]) >= int(result["_rowid"]):
        raise ValidationError("baseline receipt must precede the result receipt")
    baseline_meta = _metadata(baseline)
    if pairing_kind == "bug":
        if str(baseline["status"]) != "failed" or str(baseline["expected"]) != "fail":
            raise ValidationError("bug baseline must be a declared failing receipt")
        if bool(baseline["environment_failure"]):
            raise ValidationError(
                "bootstrap/environment failure cannot be a target baseline"
            )
        if baseline_meta.get("failure_class") != "target_failure":
            raise ValidationError(
                "bug baseline must be explicitly classified as target_failure with evidence"
            )
    else:
        if str(baseline["status"]) != "passed" or baseline["exit_code"] != 0:
            raise ValidationError("performance baseline must be a recorded passing run")
        if str(baseline["expected"]) not in ("record", "pass"):
            raise ValidationError("performance baseline expectation must be record/pass")
    if str(result["status"]) != "passed" or result["exit_code"] != 0:
        raise ValidationError("result receipt must be a passing command")
    if not _artifact_present(store, baseline["log_artifact_id"]):
        raise ValidationError("baseline log artifact is missing")
    if not _artifact_present(store, result["log_artifact_id"]):
        raise ValidationError("result log artifact is missing")
    if artifacts is not None:
        for label, check in (("baseline", baseline), ("result", result)):
            try:
                artifacts.read_bytes(str(check["log_artifact_id"]))
            except Exception as exc:
                raise ValidationError(f"{label} log artifact failed integrity check") from exc
    test_identity: dict = {}
    if pairing_kind == "bug":
        if baseline["command_json"] != result["command_json"]:
            raise ValidationError("bug baseline and result commands must match")
        result_meta = _metadata(result)
        baseline_cwd = _relative_execution_cwd(store, baseline, baseline_meta)
        result_cwd = _relative_execution_cwd(store, result, result_meta)
        if baseline_cwd is None or result_cwd is None:
            raise ValidationError(
                "bug baseline and result execution cwd identity is missing or escapes "
                "the registered workspace"
            )
        if baseline_cwd != result_cwd:
            raise ValidationError("bug baseline and result execution cwd must match")
        baseline_env = baseline_meta.get("environment_fingerprint")
        result_env = result_meta.get("environment_fingerprint")
        if baseline_env != result_env:
            raise ValidationError("bug baseline and result environments must match")
        baseline_override = baseline_meta.get(
            "execution_environment_override_fingerprint"
        )
        result_override = result_meta.get(
            "execution_environment_override_fingerprint"
        )
        if baseline_override != result_override:
            raise ValidationError("bug baseline and result execution config must match")
        try:
            argv_identity = json.loads(baseline["command_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            argv_identity = []
        test_identity = {
            "argv": argv_identity,
            "execution_cwd": baseline_cwd,
            "environment_fingerprint": baseline_env,
            "environment_override_fingerprint": baseline_override,
        }
    existing_pairing = store.one(
        "SELECT * FROM check_pairings WHERE result_check_id = ?",
        (result_check_id,),
    )
    if existing_pairing is not None:
        if (
            existing_pairing["task_id"] == task_id
            and existing_pairing["baseline_check_id"] == baseline_check_id
            and existing_pairing["result_check_id"] == result_check_id
            and existing_pairing["pairing_kind"] == pairing_kind
        ):
            return str(existing_pairing["id"])
        raise ConflictError("result receipt is already paired")
    # A baseline is an immutable reproduction and may support multiple later
    # result receipts while every result remains bound to exactly one baseline.
    pairing_id = new_id("pair")
    metadata = {"rationale": rationale} if rationale else {}
    if test_identity:
        metadata["test_identity"] = test_identity
    try:
        with store.tx(immediate=True):
            store.execute(
                """
                INSERT INTO check_pairings(id, task_id, plan_id, baseline_check_id,
                                           result_check_id, pairing_kind,
                                           baseline_fingerprint, result_fingerprint,
                                           command_fingerprint, environment_fingerprint,
                                           created_by, created_at, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pairing_id,
                    task_id,
                    str(baseline["plan_id"]),
                    baseline_check_id,
                    result_check_id,
                    pairing_kind,
                    baseline["subject_fingerprint"] or "",
                    result["subject_fingerprint"] or "",
                    sha256_text(str(baseline["command_json"] or "")),
                    json.dumps(
                        {
                            "environment": _metadata(baseline).get(
                                "environment_fingerprint"
                            ),
                            "override": _metadata(baseline).get(
                                "execution_environment_override_fingerprint"
                            ),
                        },
                        sort_keys=True,
                    ),
                    created_by,
                    store.now_text(),
                    canonical_json(metadata),
                ),
            )
            record_event(
                store,
                "task",
                task_id,
                "task.check_pairing_recorded",
                task_id=task_id,
                payload={
                    "pairing_id": pairing_id,
                    "baseline_check_id": baseline_check_id,
                    "result_check_id": result_check_id,
                    "pairing_kind": pairing_kind,
                },
                actor=actor,
            )
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            raise ConflictError("a check receipt is already paired") from exc
        raise
    return pairing_id


def pairing_for_result(store: Store, result_check_id: str):
    return store.one(
        "SELECT * FROM check_pairings WHERE result_check_id = ?", (result_check_id,)
    )


def get_pairing(store: Store, pairing_id: str):
    row = store.one("SELECT * FROM check_pairings WHERE id = ?", (pairing_id,))
    if row is None:
        raise NotFoundError(f"check pairing not found: {pairing_id}")
    return row


def list_pairings(store: Store, task_id: str) -> list:
    return store.all(
        "SELECT * FROM check_pairings WHERE task_id = ? ORDER BY created_at, id",
        (task_id,),
    )


def auto_pair_bug_result(store: Store, result_check_id: str, artifacts=None) -> str | None:
    """Pair a new fixed receipt with the latest classified baseline, if valid."""
    result = _check_with_rowid(store, result_check_id)
    if result is None or result["kind"] != "fixed" or result["plan_id"] is None:
        return None
    if pairing_for_result(store, result_check_id) is not None:
        return None
    candidates = store.all(
        """
        SELECT *, rowid AS _rowid FROM checks
         WHERE task_id = ? AND plan_id = ? AND kind = 'baseline'
           AND status = 'failed' AND expected = 'fail'
           AND environment_failure = 0 AND rowid < ?
         ORDER BY rowid DESC
        """,
        (result["task_id"], result["plan_id"], int(result["_rowid"])),
    )
    for baseline in candidates:
        if _metadata(baseline).get("failure_class") != "target_failure":
            continue
        if baseline["command_json"] != result["command_json"]:
            continue
        try:
            return pair_check_receipts(
                store,
                task_id=str(result["task_id"]),
                baseline_check_id=str(baseline["id"]),
                result_check_id=result_check_id,
                pairing_kind="bug",
                created_by="auto-pair",
                rationale="matching command and environment after a tracked source change",
                artifacts=artifacts,
                actor="auto-pair",
            )
        except (ValidationError, ConflictError):
            continue
    return None
