from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pearcontrib import check_runner, evidence, leases, pairings, reviews, worktrees
from pearcontrib.publication import evaluate_publication_readiness
from pearcontrib.service import Core
from pearcontrib.tasks import create_task, update_task
from pearcontrib.workspaces import latest_workspace
from phase2_support import Phase2Runner, init_git_repo
from support import FakeClock, make_grant, make_plan, make_repository


BUG_COMMAND = [
    "python3",
    "-c",
    "import pathlib,sys; sys.exit(0 if pathlib.Path('code.py').read_text().strip()=='FIXED' else 1)",
]


class BugBaselineIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.core = Core.open(self.base / "state", clock=self.clock, recover_on_open=False)
        self.repository_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="bug",
            title="Baseline identity",
            stage="implementing",
            next_action="implement",
        )
        self.plan_id = make_plan(
            self.core,
            self.task_id,
            criteria=[
                {"statement": "Bug is reproduced", "check_kind": "baseline"},
                {"statement": "Bug is fixed", "check_kind": "fixed"},
            ],
        )
        self.repo_path = init_git_repo(self.base / "repo")
        (self.repo_path / "code.py").write_text("BROKEN\n", encoding="utf-8")
        self.runner = Phase2Runner(fake_gh=object())
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )
        worktrees.capture_owned_workspace(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("local_execute", "create_pr"),
        )
        self.held = leases.acquire_work_leases(
            self.core.store, self.task_id, "alice", 300
        )
        self.lease = next(
            lease.ref for lease in self.held
            if lease.resource == f"task:{self.task_id}"
        )

    def tearDown(self) -> None:
        for lease in self.held:
            try:
                leases.release(self.core.store, lease.ref)
            except Exception:
                pass
        self.core.close()
        self.temporary.cleanup()

    def _add(self, name, kind, command, expected, **kwargs):
        return check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name=name,
            kind=kind,
            command=command,
            expected=expected,
            **kwargs,
        )

    def _run(self, name):
        return check_runner.run_check(
            self.core.store,
            self.runner,
            self.core.artifacts,
            self.core.authorizer,
            task_id=self.task_id,
            name=name,
            identity="alice",
            lease=self.lease,
            worktree_path=self.repo_path,
            owner="alice",
        )

    def _pair_baseline_and_fix(self) -> str:
        self._add("baseline-A", "baseline", BUG_COMMAND, "fail")
        baseline = self._run("baseline-A")
        self.assertEqual(baseline.status, "failed")
        pairings.classify_check(
            self.core.store,
            baseline.check_id,
            classification="target_failure",
            rationale="assertion fails on the unfixed source",
            source="test",
        )
        (self.repo_path / "code.py").write_text("FIXED\n", encoding="utf-8")
        self._add("fixed-A", "fixed", BUG_COMMAND, "pass")
        fixed = self._run("fixed-A")
        self.assertEqual(fixed.status, "passed")
        pairing = pairings.pairing_for_result(self.core.store, fixed.check_id)
        self.assertIsNotNone(pairing)
        self.assertEqual(pairing["baseline_check_id"], baseline.check_id)
        self._finalize_fingerprint()
        update_task(
            self.core.store,
            self.task_id,
            stage="verifying",
            next_action="verify publication readiness",
        )
        return fixed.check_id

    def _finalize_fingerprint(self) -> None:
        workspace = latest_workspace(self.core.store, self.task_id)
        fingerprint = workspace["fingerprint"]
        for category in ("dedup", "policy"):
            evidence.record_observation(
                self.core.store,
                task_id=self.task_id,
                category=category,
                statement="complete",
                source="test",
                subject_fingerprint=fingerprint,
                metadata={"complete": True, "outcome": "complete"},
            )
        reviews.create_review(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=fingerprint,
        )

    def _readiness(self):
        return evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=self.task_id,
            identity="alice",
        )

    def _assert_historical_baseline_stale(self) -> None:
        result = self._readiness()
        self.assertFalse(result.ready)
        self.assertTrue(
            "missing_profile_check:baseline" in result.blockers
            or "missing_required_check:baseline-A" in result.blockers,
            result.blockers,
        )
        self.assertIn("missing_criterion_check:baseline", result.blockers)

    def test_unrun_required_baseline_b_blocks_publication(self) -> None:
        self._add("baseline-B", "baseline", ["python3", "-c", "raise SystemExit(1)"], "fail")
        self._pair_baseline_and_fix()
        result = self._readiness()
        self.assertFalse(result.ready)
        self.assertIn("missing_required_check:baseline-B", result.blockers)
        self.assertNotIn("missing_required_check:baseline-A", result.blockers)

    def test_repeated_fixed_result_reuses_historical_baseline(self) -> None:
        fixed_check_id = self._pair_baseline_and_fix()
        self.assertTrue(self._readiness().ready)
        first_pairing = pairings.pairing_for_result(
            self.core.store, fixed_check_id
        )
        repeated = self._run("fixed-A")
        self.assertEqual(repeated.status, "passed")
        second_pairing = pairings.pairing_for_result(
            self.core.store, repeated.check_id
        )
        self.assertIsNotNone(second_pairing)
        self.assertEqual(
            second_pairing["baseline_check_id"],
            first_pairing["baseline_check_id"],
        )
        self.assertEqual(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM check_pairings WHERE task_id = ?",
                (self.task_id,),
            ),
            2,
        )
        self.assertTrue(self._readiness().ready)

    def test_changed_historical_baseline_command_is_not_eligible(self) -> None:
        self._pair_baseline_and_fix()
        self.assertTrue(self._readiness().ready)
        self._add(
            "baseline-A",
            "baseline",
            BUG_COMMAND + ["changed"],
            "fail",
        )
        self._assert_historical_baseline_stale()

    def test_changed_historical_baseline_environment_is_not_eligible(self) -> None:
        self._pair_baseline_and_fix()
        self.assertTrue(self._readiness().ready)
        self._add(
            "baseline-A",
            "baseline",
            BUG_COMMAND,
            "fail",
            environment={"PC_MODE": "different"},
        )
        self._assert_historical_baseline_stale()

    def test_changed_historical_baseline_timeout_is_not_eligible(self) -> None:
        self._pair_baseline_and_fix()
        self.assertTrue(self._readiness().ready)
        self._add(
            "baseline-A",
            "baseline",
            BUG_COMMAND,
            "fail",
            timeout_seconds=17,
        )
        self._assert_historical_baseline_stale()


class CurrentBaselineClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.core = Core.open(self.base / "state", clock=FakeClock(), recover_on_open=False)
        self.repository_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="bug",
            title="Bootstrap baseline",
            stage="verifying",
            next_action="verify",
        )
        self.plan_id = make_plan(
            self.core,
            self.task_id,
            criteria=[{"statement": "Bug is fixed", "check_kind": "fixed"}],
        )
        self.repo_path = init_git_repo(self.base / "repo")
        self.runner = Phase2Runner(fake_gh=object())
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )
        state = worktrees.capture_owned_workspace(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )
        self.fingerprint = state.fingerprint
        for category in ("dedup", "policy"):
            evidence.record_observation(
                self.core.store,
                task_id=self.task_id,
                category=category,
                statement="complete",
                source="test",
                subject_fingerprint=self.fingerprint,
                metadata={"complete": True, "outcome": "complete"},
            )
        reviews.create_review(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=self.fingerprint,
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("create_pr",),
        )

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _record(self, kind, status, exit_code, failure_class=None):
        log_id = self.core.artifacts.put_bytes(b"log\n", media_type="text/plain")
        metadata = {"failure_class": failure_class} if failure_class else {}
        return evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            name=f"{kind}-check",
            kind=kind,
            status=status,
            expected="fail" if kind == "baseline" else "pass",
            commands=["python3", "-m", "unittest"],
            exit_code=exit_code,
            log_artifact_id=log_id,
            subject_fingerprint=self.fingerprint,
            metadata=metadata,
        )

    def _readiness(self):
        return evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=self.task_id,
            identity="alice",
        )

    def test_bootstrap_classification_cannot_satisfy_same_checkpoint_baseline(self) -> None:
        baseline_id = self._record("baseline", "failed", 1, failure_class="bootstrap")
        self._record("fixed", "passed", 0)
        result = self._readiness()
        self.assertFalse(result.ready)
        self.assertIn("bug_baseline_not_target_failure", result.blockers)
        metadata = json.loads(
            self.core.store.one(
                "SELECT metadata_json FROM checks WHERE id = ?", (baseline_id,)
            )["metadata_json"]
        )
        self.assertEqual(metadata["failure_class"], "bootstrap")

    def test_unclassified_baseline_cannot_satisfy_current_readiness(self) -> None:
        self._record("baseline", "failed", 1)
        self._record("fixed", "passed", 0)
        result = self._readiness()
        self.assertFalse(result.ready)
        self.assertIn("unsatisfied_profile_check:baseline", result.blockers)


if __name__ == "__main__":
    unittest.main()
