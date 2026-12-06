from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import check_runner, leases, publish, worktrees
from pearcontrib.errors import AuthorizationError, ValidationError
from pearcontrib.gitops import capture_git_state
from pearcontrib.service import Core
from pearcontrib.tasks import create_task
from phase2_support import Phase2Runner, init_git_repo, run_git
from support import FakeClock, make_grant, make_plan, make_repository


class GitAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.repo_path = init_git_repo(self.base / "repo")
        self.runner = Phase2Runner(fake_gh=object())

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_tracked_untracked_and_symlink_drift_changes_fingerprint(self) -> None:
        first = capture_git_state(self.runner, self.repo_path)
        self.assertFalse(first.unborn)
        self.assertFalse(first.dirty)
        (self.repo_path / "code.py").write_text("VALUE = 2\n", encoding="utf-8")
        second = capture_git_state(self.runner, self.repo_path)
        self.assertTrue(second.dirty)
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        (self.repo_path / "new.txt").write_text("one", encoding="utf-8")
        third = capture_git_state(self.runner, self.repo_path)
        self.assertNotEqual(second.fingerprint, third.fingerprint)
        (self.repo_path / "new.txt").write_text("two", encoding="utf-8")
        fourth = capture_git_state(self.runner, self.repo_path)
        self.assertNotEqual(third.fingerprint, fourth.fingerprint)
        (self.repo_path / "link").symlink_to("/etc/passwd")
        fifth = capture_git_state(self.runner, self.repo_path)
        self.assertNotEqual(fourth.fingerprint, fifth.fingerprint)
        self.assertIn("link", [entry["path"] for entry in fifth.status_entries])

    def test_unborn_and_detached_head_are_reported(self) -> None:
        unborn = self.base / "unborn"
        unborn.mkdir()
        run_git(unborn, "init", "-b", "main")
        state = capture_git_state(self.runner, unborn)
        self.assertTrue(state.unborn)
        self.assertIsNone(state.head_sha)
        self.assertFalse(state.detached)
        run_git(self.repo_path, "checkout", "--detach", "HEAD")
        detached = capture_git_state(self.runner, self.repo_path)
        self.assertTrue(detached.detached)
        self.assertIsNone(detached.branch)
        self.assertIsNotNone(detached.head_sha)


class WorkspaceOwnershipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.core = Core.open(self.base / "state", clock=self.clock, recover_on_open=False)
        self.repo_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repo_id,
            kind="feature",
            title="Check workspace",
            stage="implementing",
            next_action="run checks",
        )
        self.repo_path = init_git_repo(self.base / "repo")
        self.runner = Phase2Runner(fake_gh=object())

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_arbitrary_or_foreign_worktree_is_rejected(self) -> None:
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repo_id,
            path=self.repo_path,
            owner="alice",
        )
        other = init_git_repo(self.base / "other")
        with self.assertRaises(ValidationError):
            worktrees.capture_owned_workspace(
                self.core.store,
                self.runner,
                task_id=self.task_id,
                repository_id=self.repo_id,
                path=other,
                owner="alice",
            )
        with self.assertRaises(ValidationError):
            worktrees.capture_owned_workspace(
                self.core.store,
                self.runner,
                task_id=self.task_id,
                repository_id=self.repo_id,
                path=self.repo_path,
                owner="mallory",
            )


class CheckRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.core = Core.open(self.base / "state", clock=self.clock, recover_on_open=False)
        self.repo_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repo_id,
            kind="feature",
            title="Check runner",
            stage="implementing",
            next_action="run checks",
        )
        self.plan_id = make_plan(self.core, self.task_id)
        self.repo_path = init_git_repo(self.base / "repo")
        self.runner = Phase2Runner(fake_gh=object())
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repo_id,
            path=self.repo_path,
            owner="alice",
        )
        worktrees.capture_owned_workspace(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repo_id,
            path=self.repo_path,
            owner="alice",
        )
        make_grant(
            self.core,
            self.repo_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("local_execute",),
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

    def _definition(self, name, command, *, expected="pass", timeout=30):
        return check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name=name,
            kind="acceptance",
            command=command,
            timeout_seconds=timeout,
            expected=expected,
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

    def test_failed_and_timed_out_commands_have_real_receipts(self) -> None:
        self._definition("fails", ["python3", "-c", "import sys; sys.exit(3)"])
        failed = self._run("fails")
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.exit_code, 3)
        self.assertIn("exit: 3", self.core.artifacts.read_bytes(failed.log_artifact_id).decode())
        self._definition(
            "timeout",
            ["python3", "-c", "import time; time.sleep(3)"],
            timeout=1,
        )
        timed_out = self._run("timeout")
        self.assertEqual(timed_out.status, "failed")
        self.assertTrue(timed_out.timed_out)
        row = self.core.store.one(
            "SELECT environment_failure FROM checks WHERE id = ?", (timed_out.check_id,)
        )
        self.assertEqual(row["environment_failure"], 1)

    def test_command_that_changes_workspace_cannot_certify_old_fingerprint(self) -> None:
        before = capture_git_state(self.runner, self.repo_path)
        self._definition(
            "mutates",
            ["python3", "-c", "open('code.py','a').write('\\n# drift\\n')"],
        )
        result = self._run("mutates")
        self.assertEqual(result.status, "stale")
        self.assertTrue(result.changed)
        self.assertEqual(result.fingerprint, before.fingerprint)
        check = self.core.store.one(
            "SELECT * FROM checks WHERE id = ?", (result.check_id,)
        )
        self.assertEqual(check["status"], "stale")
        self.assertIn("fingerprint changed", check["status_reason"])

    def test_execution_grant_is_required(self) -> None:
        self.core.authorizer.revoke(
            str(
                self.core.store.one(
                    "SELECT id FROM grants WHERE task_id = ?", (self.task_id,)
                )["id"]
            )
        )
        marker = self.base / "should-not-exist"
        self._definition(
            "granted", ["python3", "-c", f"open({str(marker)!r},'w').write('x')"]
        )
        with self.assertRaises(AuthorizationError):
            self._run("granted")
        self.assertFalse(marker.exists())

    def test_commit_requires_lease_and_commit_grant(self) -> None:
        make_grant(
            self.core,
            self.repo_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("commit",),
        )
        (self.repo_path / "code.py").write_text("VALUE = 5\n", encoding="utf-8")
        with self.assertRaises(ValidationError):
            publish.commit_changes(
                self.core,
                self.runner,
                task_id=self.task_id,
                identity="alice",
                worktree_path=self.repo_path,
                message="commit without lease",
                owner="alice",
            )
        result = publish.commit_changes(
            self.core,
            self.runner,
            task_id=self.task_id,
            identity="alice",
            worktree_path=self.repo_path,
            message="commit with lease",
            owner="alice",
            lease=self.lease,
            paths=["code.py"],
        )
        self.assertEqual(len(result["commit"]), 40)


if __name__ == "__main__":
    unittest.main()
