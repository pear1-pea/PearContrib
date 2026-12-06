from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import check_runner, leases, pairings, worktrees
from pearcontrib.errors import ValidationError
from pearcontrib.publication import evaluate_publication_readiness
from pearcontrib.service import Core
from pearcontrib.tasks import create_task
from phase2_support import Phase2Runner, init_git_repo
from support import FakeClock, make_grant, make_plan, make_repository

COMMAND = ["python3", "test.py"]


class ExecutionIdentityTests(unittest.TestCase):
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
            title="Test identity",
            stage="implementing",
            next_action="implement",
        )
        self.plan_id = make_plan(
            self.core,
            self.task_id,
            criteria=[{"statement": "Bug is fixed", "check_kind": "fixed"}],
        )
        self.runner = Phase2Runner(fake_gh=object())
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

    def _register(
        self,
        name: str,
        code: str,
        suites: dict[str, int],
        *,
        test_source: str | None = None,
    ) -> Path:
        path = init_git_repo(self.base / name)
        (path / "code.py").write_text(code, encoding="utf-8")
        for suite, exit_code in suites.items():
            directory = path / suite
            directory.mkdir()
            (directory / "test.py").write_text(
                test_source or f"raise SystemExit({exit_code})\n", encoding="utf-8"
            )
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=path,
            owner="alice",
        )
        return path

    def _add(self, name, kind, cwd, expected):
        return check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name=name,
            kind=kind,
            command=COMMAND,
            cwd=cwd,
            expected=expected,
        )

    def _run(self, name, path):
        return check_runner.run_check(
            self.core.store,
            self.runner,
            self.core.artifacts,
            self.core.authorizer,
            task_id=self.task_id,
            name=name,
            identity="alice",
            lease=self.lease,
            worktree_path=path,
            owner="alice",
        )

    def _classify(self, check_id):
        pairings.classify_check(
            self.core.store,
            check_id,
            classification="target_failure",
            rationale="the target test fails before the fix",
            source="test",
        )

    def test_different_relative_cwd_does_not_auto_pair_after_code_change(self) -> None:
        path = self._register("repo", "BROKEN\n", {"suite_a": 1, "suite_b": 0})
        self._add("identity-baseline", "baseline", "suite_a", "fail")
        baseline = self._run("identity-baseline", path)
        self.assertEqual(baseline.status, "failed")
        self._classify(baseline.check_id)
        (path / "code.py").write_text("FIXED\n", encoding="utf-8")
        self._add("identity-fixed", "fixed", "suite_b", "pass")
        fixed = self._run("identity-fixed", path)
        self.assertEqual(fixed.status, "passed")
        self.assertIsNone(pairings.pairing_for_result(self.core.store, fixed.check_id))
        with self.assertRaises(ValidationError):
            pairings.pair_check_receipts(
                self.core.store,
                task_id=self.task_id,
                baseline_check_id=baseline.check_id,
                result_check_id=fixed.check_id,
                pairing_kind="bug",
                created_by="test",
                artifacts=self.core.artifacts,
            )

    def test_different_relative_cwd_is_rejected_in_current_comparison(self) -> None:
        path = self._register("repo", "BROKEN\n", {"suite_a": 1, "suite_b": 0})
        self._add("identity-baseline", "baseline", "suite_a", "fail")
        baseline = self._run("identity-baseline", path)
        self._classify(baseline.check_id)
        self._add("identity-fixed", "fixed", "suite_b", "pass")
        fixed = self._run("identity-fixed", path)
        self.assertEqual(fixed.status, "passed")
        self.assertIsNone(pairings.pairing_for_result(self.core.store, fixed.check_id))
        readiness = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=self.task_id,
            identity="alice",
        )
        self.assertFalse(readiness.ready)
        self.assertIn("bug_baseline_fixed_cwd_mismatch", readiness.blockers)

    def test_equivalent_relative_cwd_in_separate_clones_can_pair(self) -> None:
        source = (
            "import pathlib, sys\n"
            "sys.exit(0 if pathlib.Path('../code.py').read_text().strip() == "
            "'FIXED' else 1)\n"
        )
        baseline_path = self._register(
            "baseline-clone", "BROKEN\n", {"suite_a": 1}, test_source=source
        )
        fixed_path = self._register(
            "fixed-clone", "FIXED\n", {"suite_a": 1}, test_source=source
        )
        self._add("identity-baseline", "baseline", "suite_a", "fail")
        baseline = self._run("identity-baseline", baseline_path)
        self.assertEqual(baseline.status, "failed")
        self._classify(baseline.check_id)
        self._add("identity-fixed", "fixed", "suite_a", "pass")
        fixed = self._run("identity-fixed", fixed_path)
        self.assertEqual(fixed.status, "passed")
        pairing = pairings.pairing_for_result(self.core.store, fixed.check_id)
        self.assertIsNotNone(pairing)
        self.assertEqual(pairing["baseline_check_id"], baseline.check_id)


if __name__ == "__main__":
    unittest.main()
