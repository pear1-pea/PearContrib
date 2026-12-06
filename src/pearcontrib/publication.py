"""Publication readiness gates and type-specific verification profiles."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from .admission import (
    HEAVY_RESOURCE,
    expired_active_leases,
    task_resource,
    unresolved_lease_reconciliations,
)
from .authorization import Authorizer
from .db import Store
from .errors import AuthorizationError, NotFoundError
from .evidence import check_satisfies_expectation, current_checks
from .fingerprint import CURRENT_CHECKPOINT_VERSION, check_row_fingerprint
from .ids import parse_time
from .plans import current_plan, get_criteria
from .reviews import latest_review
from .snapshots import latest_overlap, latest_snapshot
from .workspaces import latest_workspace

# A requirement is either a single check kind or alternatives. No generic E2E
# gate exists: E2E is required only when a plan criterion names it.
PROFILE_REQUIREMENTS: dict[str, list[tuple[tuple[str, ...], str]]] = {
    "bug": [(("baseline",), "fail"), (("fixed",), "pass")],
    "feature": [(("acceptance",), "pass")],
    "docs": [(("docs", "build", "lint"), "pass")],
    "perf": [
        (("benchmark_baseline",), "record"),
        (("benchmark_result",), "pass"),
    ],
    "chore": [],
}


@dataclass
class Readiness:
    ready: bool
    blockers: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)


def _latest_by_kind_name(checks: list) -> list:
    latest: dict[tuple[str, str], object] = {}
    for check in sorted(checks, key=lambda row: (row["created_at"], row["_seq"])):
        latest[(str(check["kind"]), str(check["name"]))] = check
    return list(latest.values())


def _metadata(check) -> dict:
    try:
        return json.loads(check["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


def _canonical_relative(value: str) -> str | None:
    parts = [part for part in value.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts:
        return "."
    if parts[0] == "..":
        return None
    return "/".join(parts)


def _relative_execution_cwd(store: Store, check, metadata: dict) -> str | None:
    value = metadata.get("workspace_relative_cwd")
    if isinstance(value, str) and value:
        return _canonical_relative(value)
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


def _paired_baseline(
    store: Store,
    task_id: str,
    plan_id: str,
    results: list,
    kinds,
    *,
    definition_fingerprints: dict[str, str] | None = None,
    definition_id: str | None = None,
):
    """Return a historical baseline explicitly linked to one current result.

    A historical receipt remains eligible only while its originating check
    definition still has the same current configuration. Pairing never requires
    the code fingerprints to match: the whole point is a before/after fix.
    """
    for result in results:
        pairing = store.one(
            "SELECT * FROM check_pairings WHERE task_id = ? AND plan_id = ? "
            "AND result_check_id = ?",
            (task_id, plan_id, result["id"]),
        )
        if pairing is None:
            continue
        baseline = store.one("SELECT * FROM checks WHERE id = ?", (pairing["baseline_check_id"],))
        if baseline is None:
            continue
        if baseline["task_id"] != task_id or baseline["plan_id"] != plan_id:
            continue
        if baseline["kind"] not in kinds:
            continue
        metadata = _metadata(baseline)
        baseline_definition = metadata.get("check_definition_id")
        if definition_id is not None and str(baseline_definition) != str(definition_id):
            continue
        if baseline_definition is not None:
            if definition_fingerprints is None:
                continue
            current = definition_fingerprints.get(str(baseline_definition))
            if current is None or metadata.get("check_definition_fingerprint") != current:
                continue
        if pairing["pairing_kind"] == "bug":
            if metadata.get("failure_class") != "target_failure":
                continue
            result_metadata = _metadata(result)
            baseline_cwd = _relative_execution_cwd(store, baseline, metadata)
            result_cwd = _relative_execution_cwd(store, result, result_metadata)
            if (baseline_cwd is None) != (result_cwd is None):
                continue
            if baseline_cwd is not None and baseline_cwd != result_cwd:
                continue
            if (
                baseline["command_json"]
                and result["command_json"]
                and baseline["command_json"] != result["command_json"]
            ):
                continue
            baseline_env = metadata.get("environment_fingerprint")
            result_env = result_metadata.get("environment_fingerprint")
            if (
                baseline_env is not None
                and result_env is not None
                and baseline_env != result_env
            ):
                continue
            baseline_override = metadata.get(
                "execution_environment_override_fingerprint"
            )
            result_override = result_metadata.get(
                "execution_environment_override_fingerprint"
            )
            if (
                baseline_override is not None
                and result_override is not None
                and baseline_override != result_override
            ):
                continue
        return baseline
    return None


def _fresh_observation(store: Store, task_id: str, category: str, fingerprint: str, now, max_age_seconds: int):
    rows = store.all(
        """
        SELECT * FROM evidence
         WHERE task_id = ? AND kind = 'observation' AND category = ? AND current = 1
         ORDER BY observed_at DESC, rowid DESC
        """,
        (task_id, category),
    )
    if not rows:
        return None
    latest = rows[0]
    if latest["subject_fingerprint"] != fingerprint:
        return None
    try:
        metadata = json.loads(latest["metadata_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        metadata = {}
    if metadata.get("complete") is False or metadata.get("outcome") in (
        "incomplete",
        "unknown",
        "blocked",
        "stale",
    ):
        return None
    age = now - parse_time(latest["observed_at"])
    if timedelta(0) <= age <= timedelta(seconds=max_age_seconds):
        return latest
    return None


def evaluate_publication_readiness(
    store: Store,
    authorizer: Authorizer,
    *,
    task_id: str,
    identity: str,
    action: str = "create_pr",
    fingerprint: str | None = None,
    target: dict | None = None,
    observation_max_age_seconds: int = 86400,
) -> Readiness:
    """Evaluate every mandatory gate without weakening failed checks."""
    task = store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if task is None:
        raise NotFoundError(f"task not found: {task_id}")
    blockers: list[str] = []
    details: dict = {"task_id": task_id, "action": action}
    workspace = latest_workspace(store, task_id)
    if fingerprint is None and workspace is not None:
        fingerprint = str(workspace["fingerprint"])
    details["fingerprint"] = fingerprint
    if workspace is not None:
        checkpoint_version = int(workspace["checkpoint_version"] or 1)
        content_complete = bool(workspace["content_complete"])
        details["workspace_checkpoint_version"] = checkpoint_version
        details["workspace_content_complete"] = content_complete
        if checkpoint_version < CURRENT_CHECKPOINT_VERSION:
            blockers.append("workspace_checkpoint_legacy")
        if not content_complete:
            blockers.append("workspace_content_incomplete")
    if fingerprint is None:
        blockers.append("workspace_fingerprint_missing")
    if task["stage"] == "archived":
        blockers.append("task_terminal")
    elif task["stage"] not in ("verifying", "publishing", "follow_up"):
        blockers.append("task_stage_not_ready")
    waiting_for_published_pr = (
        task["execution_status"] == "waiting"
        and action in ("create_pr", "push")
        and store.one(
            "SELECT 1 FROM pull_requests WHERE task_id = ? LIMIT 1", (task_id,)
        )
        is not None
    )
    if (
        task["execution_status"] in ("blocked", "waiting", "paused", "failed")
        and not waiting_for_published_pr
    ):
        blockers.append("task_not_actionable")
    pending_reconciliation = unresolved_lease_reconciliations(
        store, [task_resource(task_id), HEAVY_RESOURCE]
    )
    expired_leases = expired_active_leases(
        store, [task_resource(task_id), HEAVY_RESOURCE]
    )
    if pending_reconciliation or expired_leases:
        blockers.append("reconciliation_required")
        details["pending_reconciliations"] = [
            {
                "resource": item["resource"],
                "lease_id": item["reference_id"],
                "previous_owner": item["previous_owner"],
            }
            for item in pending_reconciliation
        ]
        details["expired_active_leases"] = [
            {
                "resource": row["resource"],
                "lease_id": row["id"],
                "owner": row["owner"],
            }
            for row in expired_leases
        ]

    plan = current_plan(store, task_id)
    if plan is None:
        blockers.append("missing_accepted_plan")
        details["plan_id"] = None
        return Readiness(False, blockers, details)
    plan_id = str(plan["id"])
    details["plan_id"] = plan_id
    criteria = get_criteria(store, plan_id)
    if not criteria:
        blockers.append("missing_acceptance_criteria")
    if not str(plan["scope"]).strip():
        blockers.append("missing_plan_scope")

    review = latest_review(store, task_id)
    if review is None:
        blockers.append("review_missing")
    elif review["status"] != "current":
        blockers.append("review_stale")
    elif review["decision"] != "approved":
        blockers.append("review_not_approved")
    elif review["plan_id"] != plan_id:
        blockers.append("review_plan_mismatch")
    elif fingerprint is None or review["subject_fingerprint"] != fingerprint:
        blockers.append("review_fingerprint_mismatch")

    if fingerprint is not None:
        now = store.now()
        for category in ("dedup", "policy"):
            if _fresh_observation(
                store,
                task_id,
                category,
                fingerprint,
                now,
                observation_max_age_seconds,
            ) is None:
                blockers.append(f"stale_or_missing_{category}_observation")
        dedup_snapshot = latest_snapshot(store, task_id, "dedup")
        if dedup_snapshot is not None and int(dedup_snapshot["item_count"]) > 0:
            overlap = latest_overlap(store, task_id)
            expected_source = f"dedup:{dedup_snapshot['id']}"
            if overlap is None or overlap["source"] != expected_source:
                blockers.append("overlap_disposition_required")
            elif overlap["disposition"] == "duplicate":
                blockers.append("overlap_duplicate")
            elif overlap["disposition"] != "continue_with_reason":
                blockers.append(f"overlap_{overlap['disposition']}")

    checks = current_checks(store, task_id, plan_id, fingerprint) if fingerprint else []
    definitions = store.all(
        "SELECT * FROM check_definitions WHERE task_id = ?", (task_id,)
    )
    definition_fingerprints = {
        str(definition["id"]): check_row_fingerprint(definition)
        for definition in definitions
    }

    def _configured_receipt_is_eligible(check) -> bool:
        metadata = _metadata(check)
        definition_id = metadata.get("check_definition_id")
        if definition_id is None:
            # Synthetic/legacy observations without a configured definition
            # remain eligible; only configured receipts can be revalidated.
            return True
        current = definition_fingerprints.get(str(definition_id))
        return (
            current is not None
            and metadata.get("check_definition_fingerprint") == current
        )

    eligible_checks = [check for check in checks if _configured_receipt_is_eligible(check)]
    latest_checks = _latest_by_kind_name(eligible_checks)
    all_latest_checks = _latest_by_kind_name(checks)
    details["current_check_count"] = len(latest_checks)
    if not latest_checks:
        blockers.append("missing_check_evidence")
    for kinds, expected in PROFILE_REQUIREMENTS.get(str(task["kind"]), []):
        require_target_failure = kinds == ("baseline",)
        matching = [check for check in latest_checks if check["kind"] in kinds]
        if not matching and kinds in (("baseline",), ("benchmark_baseline",)):
            paired = _paired_baseline(
                store,
                task_id,
                plan_id,
                latest_checks,
                kinds,
                definition_fingerprints=definition_fingerprints,
            )
            if paired is not None:
                matching = [paired]
        if not matching:
            blockers.append(f"missing_profile_check:{'/'.join(kinds)}")
            continue
        if not all(
            check_satisfies_expectation(
                check, expected, require_target_failure=require_target_failure
            )
            for check in matching
        ):
            blockers.append(f"unsatisfied_profile_check:{'/'.join(kinds)}")

    if str(task["kind"]) == "bug":
        baseline = [check for check in latest_checks if check["kind"] == "baseline"]
        fixed = [check for check in latest_checks if check["kind"] == "fixed"]
        if baseline and fixed:
            baseline_check = baseline[0]
            fixed_check = fixed[0]
            if int(baseline_check["_seq"]) > int(fixed_check["_seq"]):
                blockers.append("bug_baseline_after_fix")
            try:
                baseline_meta = json.loads(baseline_check["metadata_json"] or "{}")
                fixed_meta = json.loads(fixed_check["metadata_json"] or "{}")
            except (TypeError, json.JSONDecodeError):
                baseline_meta, fixed_meta = {}, {}
            if (
                bool(baseline_check["environment_failure"])
                or baseline_meta.get("failure_class") != "target_failure"
            ):
                blockers.append("bug_baseline_not_target_failure")
            baseline_cwd = _relative_execution_cwd(store, baseline_check, baseline_meta)
            fixed_cwd = _relative_execution_cwd(store, fixed_check, fixed_meta)
            if (baseline_cwd is None) != (fixed_cwd is None):
                blockers.append("bug_baseline_fixed_cwd_mismatch")
            elif baseline_cwd is not None and baseline_cwd != fixed_cwd:
                blockers.append("bug_baseline_fixed_cwd_mismatch")
            if (
                baseline_meta.get("environment_fingerprint")
                and fixed_meta.get("environment_fingerprint")
                and baseline_meta["environment_fingerprint"]
                != fixed_meta["environment_fingerprint"]
            ):
                blockers.append("bug_baseline_fixed_environment_mismatch")
            baseline_override = baseline_meta.get(
                "execution_environment_override_fingerprint"
            )
            fixed_override = fixed_meta.get(
                "execution_environment_override_fingerprint"
            )
            if (
                baseline_override
                and fixed_override
                and baseline_override != fixed_override
            ):
                blockers.append("bug_baseline_fixed_environment_mismatch")
            if (
                baseline_check["command_json"]
                and fixed_check["command_json"]
                and baseline_check["command_json"] != fixed_check["command_json"]
            ):
                blockers.append("bug_baseline_fixed_command_mismatch")

    for definition in definitions:
        if not bool(definition["required"]):
            continue
        matching = []
        current_definition_fingerprint = check_row_fingerprint(definition)
        definition_kind = str(definition["kind"])
        require_target_failure = definition_kind == "baseline"
        for check in all_latest_checks:
            metadata = _metadata(check)
            if metadata.get("check_definition_id") == definition["id"]:
                matching.append((check, metadata))
        if not matching and definition_kind in (
            "baseline",
            "benchmark_baseline",
        ):
            # A historical baseline may stand in only for the exact required
            # definition, and only while that definition's execution contract
            # (command/cwd/env/timeout/required/expected) is still current.
            paired = _paired_baseline(
                store,
                task_id,
                plan_id,
                latest_checks,
                (definition_kind,),
                definition_fingerprints=definition_fingerprints,
                definition_id=str(definition["id"]),
            )
            if paired is not None and check_satisfies_expectation(
                paired,
                str(definition["expected"]),
                require_target_failure=require_target_failure,
            ):
                continue
        if not matching:
            blockers.append(f"missing_required_check:{definition['name']}")
        elif any(
            metadata.get("check_definition_fingerprint")
            != current_definition_fingerprint
            for _, metadata in matching
        ):
            blockers.append(
                f"stale_required_check_definition:{definition['name']}"
            )
        elif not all(
            check_satisfies_expectation(
                check,
                str(definition["expected"]),
                require_target_failure=require_target_failure,
            )
            for check, _ in matching
        ):
            blockers.append(f"unsatisfied_required_check:{definition['name']}")

    for criterion in criteria:
        if not criterion["required"] or criterion["check_kind"] is None:
            continue
        required_kind = str(criterion["check_kind"])
        require_target_failure = required_kind == "baseline"
        matching = [check for check in latest_checks if check["kind"] == required_kind]
        if not matching and required_kind in ("baseline", "benchmark_baseline"):
            # A criterion can also consume a validated historical reproduction
            # through the same exact task/plan/definition/test-identity pairing
            # used by profile and required-definition checks.
            paired = _paired_baseline(
                store,
                task_id,
                plan_id,
                latest_checks,
                (required_kind,),
                definition_fingerprints=definition_fingerprints,
            )
            if paired is not None:
                matching = [paired]
        if not matching:
            blockers.append(f"missing_criterion_check:{required_kind}")
        elif not all(
            check_satisfies_expectation(
                check, require_target_failure=require_target_failure
            )
            for check in matching
        ):
            blockers.append(f"unsatisfied_criterion_check:{required_kind}")

    try:
        authorization = authorizer.require(
            identity=identity,
            action=action,
            repository_id=str(task["repository_id"]),
            task_id=task_id,
            plan_id=plan_id,
            subject_fingerprint=fingerprint,
            target=target,
        )
        details["authorization_id"] = authorization.grant_id
    except AuthorizationError:
        blockers.append("authorization_denied")
        details["authorization_id"] = None

    return Readiness(not blockers, blockers, details)
