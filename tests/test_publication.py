from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from pearcontrib import admission, evidence, leases, pairings
from pearcontrib.publication import evaluate_publication_readiness
from pearcontrib.service import Core
from pearcontrib.tasks import update_task
from support import (
    FakeClock,
    make_check,
    make_grant,
    make_observation,
    make_plan,
    make_repository,
    make_review,
    make_task,
    make_workspace,
)


DEFAULT_CRITERIA = {
    "feature": [{"statement": "Accepted behavior is verified", "check_kind": "acceptance"}],
    "bug": [{"statement": "Bug is reproduced and fixed", "check_kind": "fixed"}],
    "docs": [{"statement": "Documentation checks pass", "check_kind": "docs"}],
    "perf": [{"statement": "Benchmark result is recorded", "check_kind": "benchmark_result"}],
    "chore": [{"statement": "Logic tests pass", "check_kind": "test"}],
}


def ready_fixture(
    core: Core,
    *,
    kind: str = "feature",
    criteria: list | None = None,
    stage: str = "verifying",
    with_review: bool = True,
    with_grant: bool = True,
    observations: tuple[str, ...] = ("dedup", "policy"),
    add_checks: bool = True,
    baseline_environment_failure: bool = False,
):
    repository_id = make_repository(
        core,
        name=f"widget-{uuid4().hex[:8]}",
        github_id=f"gh-{uuid4().hex[:12]}",
    )
    task_id = make_task(core, repository_id, kind=kind, stage=stage)
    plan_id = make_plan(core, task_id, criteria=criteria or DEFAULT_CRITERIA[kind])
    workspace = make_workspace(core, task_id)
    fingerprint = workspace.fingerprint
    for category in observations:
        make_observation(core, task_id, category, fingerprint)
    if add_checks:
        if kind == "bug":
            baseline_id = make_check(
                core,
                task_id,
                plan_id,
                fingerprint,
                kind="baseline",
                name="baseline-check",
                status="failed",
                expected="fail",
                exit_code=1,
                environment_failure=baseline_environment_failure,
            )
            if not baseline_environment_failure:
                # Synthetic fixtures that intentionally represent a valid
                # target reproduction carry the same explicit classification
                # that real receipts require.
                pairings.classify_check(
                    core.store,
                    baseline_id,
                    classification="target_failure",
                    rationale="synthetic target reproduction",
                    source="test",
                )
            make_check(
                core,
                task_id,
                plan_id,
                fingerprint,
                kind="fixed",
                name="fixed-check",
                status="passed",
            )
        elif kind == "feature":
            make_check(
                core, task_id, plan_id, fingerprint, kind="acceptance", name="acceptance"
            )
        elif kind == "docs":
            make_check(core, task_id, plan_id, fingerprint, kind="docs", name="docs")
        elif kind == "perf":
            make_check(
                core,
                task_id,
                plan_id,
                fingerprint,
                kind="benchmark_baseline",
                name="benchmark-baseline",
                status="passed",
                expected="record",
            )
            make_check(
                core,
                task_id,
                plan_id,
                fingerprint,
                kind="benchmark_result",
                name="benchmark-result",
                status="passed",
            )
        elif kind == "chore":
            make_check(core, task_id, plan_id, fingerprint, kind="test", name="logic")
    if with_review:
        make_review(core, task_id, plan_id, fingerprint)
    grant_id = (
        make_grant(
            core,
            repository_id,
            task_id=task_id,
            plan_id=plan_id,
            actions=("create_pr",),
        )
        if with_grant
        else None
    )
    return {
        "repository_id": repository_id,
        "task_id": task_id,
        "plan_id": plan_id,
        "fingerprint": fingerprint,
        "grant_id": grant_id,
    }


def readiness(core: Core, task_id: str, **kwargs):
    return evaluate_publication_readiness(
        core.store, core.authorizer, task_id=task_id, identity="alice", **kwargs
    )


class PublicationReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.core = Core.open(Path(self.temporary.name) / "state", clock=self.clock)

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_complete_feature_is_ready_without_e2e(self) -> None:
        fixture = ready_fixture(self.core, kind="feature")
        result = readiness(self.core, fixture["task_id"])
        self.assertTrue(result.ready, result.blockers)
        self.assertEqual(result.blockers, [])
        checks = evidence.list_checks(self.core.store, fixture["task_id"])
        self.assertNotIn("e2e", {check["kind"] for check in checks})

    def test_missing_review_blocks(self) -> None:
        fixture = ready_fixture(self.core, with_review=False)
        result = readiness(self.core, fixture["task_id"])
        self.assertFalse(result.ready)
        self.assertIn("review_missing", result.blockers)

    def test_latest_changes_requested_review_blocks(self) -> None:
        fixture = ready_fixture(self.core)
        make_review(
            self.core,
            fixture["task_id"],
            fixture["plan_id"],
            fixture["fingerprint"],
            decision="changes_requested",
        )
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("review_not_approved", result.blockers)

    def test_missing_dedup_or_policy_observation_blocks(self) -> None:
        fixture = ready_fixture(self.core, observations=("dedup",))
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("stale_or_missing_policy_observation", result.blockers)
        fixture = ready_fixture(self.core, observations=("policy",))
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("stale_or_missing_dedup_observation", result.blockers)

    def test_old_observations_expire(self) -> None:
        fixture = ready_fixture(self.core)
        self.clock.advance(25 * 60 * 60)
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("stale_or_missing_dedup_observation", result.blockers)
        self.assertIn("stale_or_missing_policy_observation", result.blockers)

    def test_changed_workspace_fingerprint_invalidates_publication(self) -> None:
        fixture = ready_fixture(self.core)
        self.assertTrue(readiness(self.core, fixture["task_id"]).ready)
        make_workspace(self.core, fixture["task_id"], head_sha="d" * 40)
        result = readiness(self.core, fixture["task_id"])
        self.assertFalse(result.ready)
        self.assertIn("review_stale", result.blockers)
        self.assertIn("missing_profile_check:acceptance", result.blockers)
        self.assertIn("stale_or_missing_dedup_observation", result.blockers)

    def test_missing_publication_authorization_blocks(self) -> None:
        fixture = ready_fixture(self.core, with_grant=False)
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("authorization_denied", result.blockers)

    def test_agent_prose_does_not_replace_check_evidence(self) -> None:
        fixture = ready_fixture(self.core, add_checks=False)
        evidence.record_conclusion(
            self.core.store,
            task_id=fixture["task_id"],
            statement="The implementation is obviously correct",
            source="agent",
        )
        result = readiness(self.core, fixture["task_id"])
        self.assertFalse(result.ready)
        self.assertIn("missing_check_evidence", result.blockers)
        self.assertIn("missing_profile_check:acceptance", result.blockers)

    def test_failed_check_is_not_overridable(self) -> None:
        fixture = ready_fixture(self.core)
        make_check(
            self.core,
            fixture["task_id"],
            fixture["plan_id"],
            fixture["fingerprint"],
            kind="acceptance",
            name="acceptance",
            status="failed",
            exit_code=1,
        )
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("unsatisfied_profile_check:acceptance", result.blockers)

    def test_bug_requires_baseline_failure_then_fixed_pass(self) -> None:
        fixture = ready_fixture(self.core, kind="bug")
        result = readiness(self.core, fixture["task_id"])
        self.assertTrue(result.ready, result.blockers)
        make_check(
            self.core,
            fixture["task_id"],
            fixture["plan_id"],
            fixture["fingerprint"],
            kind="baseline",
            name="baseline-check",
            status="failed",
            expected="fail",
            exit_code=1,
            environment_failure=True,
        )
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("unsatisfied_profile_check:baseline", result.blockers)

    def test_bug_environment_failure_is_not_reproduction(self) -> None:
        fixture = ready_fixture(self.core, kind="bug", baseline_environment_failure=True)
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("unsatisfied_profile_check:baseline", result.blockers)

    def test_docs_and_perf_profiles(self) -> None:
        docs = ready_fixture(self.core, kind="docs")
        self.assertTrue(readiness(self.core, docs["task_id"]).ready)
        perf = ready_fixture(self.core, kind="perf")
        self.assertTrue(readiness(self.core, perf["task_id"]).ready)
        make_check(
            self.core,
            perf["task_id"],
            perf["plan_id"],
            perf["fingerprint"],
            kind="benchmark_result",
            name="benchmark-result",
            status="failed",
            exit_code=1,
        )
        result = readiness(self.core, perf["task_id"])
        self.assertIn("unsatisfied_profile_check:benchmark_result", result.blockers)

    def test_explicit_e2e_criterion_is_required(self) -> None:
        criteria = [
            {"statement": "Browser flow works", "check_kind": "e2e"},
        ]
        fixture = ready_fixture(self.core, kind="feature", criteria=criteria)
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("missing_criterion_check:e2e", result.blockers)
        make_check(
            self.core,
            fixture["task_id"],
            fixture["plan_id"],
            fixture["fingerprint"],
            kind="e2e",
            name="browser-flow",
        )
        result = readiness(self.core, fixture["task_id"])
        self.assertTrue(result.ready, result.blockers)

    def test_wrong_stage_is_not_publication_ready(self) -> None:
        fixture = ready_fixture(self.core)
        update_task(
            self.core.store,
            fixture["task_id"],
            stage="implementing",
            next_action="revise implementation",
        )
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("task_stage_not_ready", result.blockers)

    def test_unconfirmed_previous_owner_blocks_publication(self) -> None:
        fixture = ready_fixture(self.core)
        old = leases.acquire_work_leases(
            self.core.store, fixture["task_id"], "old-worker", 1
        )
        self.clock.advance(2)
        leases.expire_due(self.core.store)
        result = readiness(self.core, fixture["task_id"])
        self.assertIn("reconciliation_required", result.blockers)
        self.assertFalse(result.ready)
        for lease in old:
            admission.confirm_lease_stopped(
                self.core.store,
                lease.id,
                confirmed_by="operator",
                evidence="worker process confirmed absent",
            )
        result = readiness(self.core, fixture["task_id"])
        self.assertTrue(result.ready, result.blockers)


if __name__ == "__main__":
    unittest.main()
