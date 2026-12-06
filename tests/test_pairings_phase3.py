from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import check_runner, evidence, leases, pairings, reviews, worktrees
from pearcontrib.errors import ValidationError
from pearcontrib.publication import evaluate_publication_readiness
from pearcontrib.service import Core
from pearcontrib.tasks import create_task, update_task
from pearcontrib.workspaces import latest_workspace
from phase2_support import Phase2Runner, init_git_repo
from support import FakeClock, make_grant, make_plan, make_repository


class BaselinePairingTests(unittest.TestCase):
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
            title="Bug baseline pairing",
            stage="implementing",
            next_action="implement",
        )
        self.plan_id = make_plan(
            self.core,
            self.task_id,
            criteria=[{"statement": "Bug is fixed", "check_kind": "fixed"}],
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
        self.leases = leases.acquire_work_leases(
            self.core.store, self.task_id, "alice", 300
        )
        self.lease = next(
            lease.ref for lease in self.leases if lease.resource == f"task:{self.task_id}"
        )

    def tearDown(self) -> None:
        for lease in self.leases:
            try:
                leases.release(self.core.store, lease.ref)
            except Exception:
                pass
        self.core.close()
        self.temporary.cleanup()

    def _run(self, name, kind, expected):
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

    def test_tracked_bug_fix_pairs_historical_baseline(self) -> None:
        command = [
            "python3",
            "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path('code.py').read_text().strip()=='FIXED' else 1)",
        ]
        check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name="bug-baseline",
            kind="baseline",
            command=command,
            expected="fail",
        )
        baseline = self._run("bug-baseline", "baseline", "fail")
        self.assertEqual(baseline.status, "failed")
        pairings.classify_check(
            self.core.store,
            baseline.check_id,
            classification="target_failure",
            rationale="assertion fails on the unfixed source",
            source="test",
        )

        (self.repo_path / "code.py").write_text("FIXED\n", encoding="utf-8")
        check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name="bug-fixed",
            kind="fixed",
            command=command,
            expected="pass",
        )
        fixed = self._run("bug-fixed", "fixed", "pass")
        self.assertEqual(fixed.status, "passed")
        baseline_row = self.core.store.one(
            "SELECT * FROM checks WHERE id = ?", (baseline.check_id,)
        )
        self.assertEqual(baseline_row["status"], "failed")
        pairing = pairings.pairing_for_result(self.core.store, fixed.check_id)
        self.assertIsNotNone(pairing)
        self.assertEqual(pairing["baseline_check_id"], baseline.check_id)

        workspace = latest_workspace(self.core.store, self.task_id)
        update_task(
            self.core.store,
            self.task_id,
            stage="verifying",
            next_action="verify",
        )
        for category in ("dedup", "policy"):
            evidence.record_observation(
                self.core.store,
                task_id=self.task_id,
                category=category,
                statement="complete",
                source="test",
                subject_fingerprint=workspace["fingerprint"],
                metadata={"complete": True, "outcome": "complete"},
            )
        reviews.create_review(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=workspace["fingerprint"],
        )
        readiness = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=self.task_id,
            identity="alice",
        )
        self.assertTrue(readiness.ready, readiness.blockers)
        self.assertNotIn("missing_profile_check:baseline", readiness.blockers)

    def test_bootstrap_failure_cannot_be_target_reproduction(self) -> None:
        check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name="bootstrap",
            kind="baseline",
            command=["definitely-not-a-real-executable"],
            expected="fail",
        )
        result = self._run("bootstrap", "baseline", "fail")
        self.assertTrue(result.timed_out is False)
        row = self.core.store.one("SELECT * FROM checks WHERE id = ?", (result.check_id,))
        self.assertEqual(row["environment_failure"], 1)
        with self.assertRaises(ValidationError):
            pairings.classify_check(
                self.core.store,
                result.check_id,
                classification="target_failure",
                rationale="should not be accepted",
            )


if __name__ == "__main__":
    unittest.main()
