from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import cli, prune, tasks, worktrees
from pearcontrib.service import Core
from pearcontrib.subprocess_runner import SubprocessRunner
from phase2_support import init_git_repo, run_git
from support import FakeClock, make_repository, make_task


class RepositoryPruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.core = Core.open(
            self.base / "state", clock=self.clock, recover_on_open=False
        )
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(
            self.core, self.repository_id, stage="implementing"
        )
        self.remote = self.base / "remote.git"
        run_git(self.base, "init", "--bare", str(self.remote))
        self.checkout = init_git_repo(self.base / "checkout")
        run_git(self.checkout, "remote", "add", "origin", str(self.remote))
        run_git(self.checkout, "push", "-u", "origin", "main")
        self.registration_id = worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.checkout,
            owner="alice",
        )
        self.runner = SubprocessRunner()

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _age(self, days: int) -> None:
        self.clock.advance(days * 86400)

    def _prune(self, **kwargs):
        return prune.prune_repositories(
            self.core.store, self.runner, stale_days=14, **kwargs
        )

    def _entry(self, report):
        return next(
            item
            for item in report["repositories"]
            if item["repository_id"] == self.repository_id
        )

    def _path_item(self, report, path):
        entry = self._entry(report)
        resolved = Path(path).resolve()
        return next(item for item in entry["paths"] if item["path"] == str(resolved))

    def test_dry_run_reports_without_deleting(self) -> None:
        self._age(20)
        report = self._prune()
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["would_delete"], [str(self.checkout.resolve())])
        self.assertTrue(self.checkout.exists())
        registration = self.core.store.one(
            "SELECT released_at FROM worktree_registrations WHERE id = ?",
            (self.registration_id,),
        )
        self.assertIsNone(registration["released_at"])

    def test_apply_deletes_clean_pushed_checkout(self) -> None:
        self._age(20)
        report = self._prune(apply=True)
        self.assertFalse(self.checkout.exists())
        self.assertEqual(report["deleted"], [str(self.checkout.resolve())])
        self.assertEqual(self._path_item(report, self.checkout)["action"], "deleted")
        registration = self.core.store.one(
            "SELECT released_at FROM worktree_registrations WHERE id = ?",
            (self.registration_id,),
        )
        self.assertIsNotNone(registration["released_at"])
        event = self.core.store.one(
            "SELECT * FROM events WHERE event_type = 'worktree.pruned'"
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["task_id"], self.task_id)

    def test_dirty_checkout_is_skipped(self) -> None:
        (self.checkout / "notes.txt").write_text("local work\n", encoding="utf-8")
        self._age(20)
        report = self._prune(apply=True)
        self.assertTrue((self.checkout / "notes.txt").exists())
        item = self._path_item(report, self.checkout)
        self.assertEqual(item["action"], "skip")
        self.assertIn("uncommitted", item["reason"])

    def test_unpushed_commit_is_skipped(self) -> None:
        (self.checkout / "code.py").write_text("VALUE = 2\n", encoding="utf-8")
        run_git(self.checkout, "add", "code.py")
        run_git(self.checkout, "commit", "-m", "local change")
        self._age(20)
        report = self._prune(apply=True)
        self.assertTrue(self.checkout.exists())
        item = self._path_item(report, self.checkout)
        self.assertEqual(item["action"], "skip")
        self.assertIn("remote-tracking", item["reason"])

    def test_recent_activity_skips_repository(self) -> None:
        report = self._prune(apply=True)
        entry = self._entry(report)
        self.assertFalse(entry["stale"])
        self.assertTrue(self.checkout.exists())

    def test_running_task_blocks_repository(self) -> None:
        tasks.update_task(
            self.core.store, self.task_id, execution_status="running"
        )
        self._age(20)
        report = self._prune(apply=True)
        self.assertTrue(self.checkout.exists())
        item = self._path_item(report, self.checkout)
        self.assertEqual(item["action"], "skip")
        self.assertIn("queued or running", item["reason"])

    def test_missing_path_is_reported(self) -> None:
        worktrees.release_worktree(self.core.store, self.registration_id)
        missing = self.base / "gone"
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=missing,
            owner="alice",
        )
        self._age(20)
        report = self._prune(apply=True)
        item = self._path_item(report, missing)
        self.assertEqual(item["action"], "missing")

    def test_non_git_directory_is_skipped(self) -> None:
        plain = self.base / "plain"
        plain.mkdir()
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=plain,
            owner="alice",
        )
        self._age(20)
        report = self._prune(apply=True)
        self.assertTrue(plain.exists())
        item = self._path_item(report, plain)
        self.assertEqual(item["action"], "skip")
        self.assertIn("not a Git checkout", item["reason"])

    def test_path_containing_state_root_is_refused(self) -> None:
        worktrees.release_worktree(self.core.store, self.registration_id)
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.base,
            owner="alice",
        )
        self._age(20)
        report = self._prune(apply=True)
        item = self._path_item(report, self.base)
        self.assertEqual(item["action"], "skip")
        self.assertIn("state root", item["reason"])

    def test_second_prune_omits_already_deleted_checkout(self) -> None:
        self._age(20)
        self._prune(apply=True)
        self.clock.advance(20 * 86400)
        report = self._prune(apply=True)
        entry = self._entry(report)
        self.assertTrue(entry["stale"])
        self.assertEqual(entry["paths"], [])

    def test_cli_parser_defaults_to_dry_run(self) -> None:
        args = cli._parser().parse_args(["repo", "prune"])
        self.assertEqual(args.handler, "repo_prune")
        self.assertTrue(args.dry_run)
        self.assertEqual(args.stale_days, 14)
        applied = cli._parser().parse_args(["repo", "prune", "--apply"])
        self.assertFalse(applied.dry_run)


if __name__ == "__main__":
    unittest.main()
