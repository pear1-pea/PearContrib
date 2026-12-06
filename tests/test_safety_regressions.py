from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from pearcontrib import check_runner, evidence, leases, reviews, worktrees
from pearcontrib.errors import ValidationError
from pearcontrib.gitops import capture_git_state, environment_fingerprint
from pearcontrib.service import Core
from pearcontrib.tasks import create_task
from pearcontrib.workspaces import latest_workspace, record_workspace
from phase2_support import Phase2Runner, init_git_repo, run_git
from support import FakeClock, make_grant, make_plan, make_repository


class UnconfirmedDescendantRunner:
    """Wrap a real runner and mark only the scripted command receipt unconfirmed."""

    def __init__(self, inner):
        self.inner = inner

    def run(self, argv, **kwargs):
        result = self.inner.run(argv, **kwargs)
        if list(argv) == ["python3", "-c", "pass"]:
            return replace(result, descendants_stopped=False)
        return result


class FingerprintContentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.repo_path = init_git_repo(self.base / "repo")
        self.runner = Phase2Runner(fake_gh=object())

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_already_dirty_tracked_edits_change_fingerprint(self) -> None:
        code = self.repo_path / "code.py"
        code.write_text("VALUE = 2\n", encoding="utf-8")
        first = capture_git_state(self.runner, self.repo_path)
        code.write_text("VALUE = 3\n", encoding="utf-8")
        second = capture_git_state(self.runner, self.repo_path)
        code.write_text("VALUE = 4\n", encoding="utf-8")
        third = capture_git_state(self.runner, self.repo_path)
        self.assertTrue(first.dirty and second.dirty and third.dirty)
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        self.assertNotEqual(second.fingerprint, third.fingerprint)
        self.assertNotEqual(first.tracked_diff_hash, second.tracked_diff_hash)

    def test_explicit_environment_override_changes_fingerprint(self) -> None:
        old = environment_fingerprint({"FEATURE_FLAG": "old"})
        new = environment_fingerprint({"FEATURE_FLAG": "new"})
        self.assertNotEqual(old, new)

    def test_staged_only_and_index_only_changes_change_fingerprint(self) -> None:
        first = capture_git_state(self.runner, self.repo_path)
        code = self.repo_path / "code.py"
        code.write_text("VALUE = 4\n", encoding="utf-8")
        run_git(self.repo_path, "add", "code.py")
        staged = capture_git_state(self.runner, self.repo_path)
        self.assertNotEqual(first.index_diff_hash, staged.index_diff_hash)
        self.assertNotEqual(first.tracked_diff_hash, staged.tracked_diff_hash)
        self.assertNotEqual(first.fingerprint, staged.fingerprint)
        # Keep the index staged but restore the worktree to HEAD content. The
        # old HEAD-vs-worktree view alone cannot see this divergence.
        code.write_text("VALUE = 1\n", encoding="utf-8")
        index_only = capture_git_state(self.runner, self.repo_path)
        self.assertEqual(staged.index_diff_hash, index_only.index_diff_hash)
        self.assertEqual(first.tracked_diff_hash, index_only.tracked_diff_hash)
        self.assertNotEqual(first.fingerprint, index_only.fingerprint)

    def test_deleted_binary_and_unborn_content_are_hashed(self) -> None:
        blob = self.repo_path / "blob.bin"
        blob.write_bytes(b"\x00\x01")
        run_git(self.repo_path, "add", "blob.bin")
        run_git(self.repo_path, "commit", "-m", "add binary")
        first = capture_git_state(self.runner, self.repo_path)
        blob.write_bytes(b"\x00\x02")
        second = capture_git_state(self.runner, self.repo_path)
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        (self.repo_path / "code.py").unlink()
        third = capture_git_state(self.runner, self.repo_path)
        self.assertNotEqual(second.fingerprint, third.fingerprint)
        self.assertIn("code.py", [entry["path"] for entry in third.status_entries])

        unborn = self.base / "unborn"
        unborn.mkdir()
        run_git(unborn, "init", "-b", "main")
        (unborn / "new.txt").write_text("one", encoding="utf-8")
        empty_index = capture_git_state(self.runner, unborn)
        run_git(unborn, "add", "new.txt")
        staged = capture_git_state(self.runner, unborn)
        (unborn / "new.txt").write_text("two", encoding="utf-8")
        edited = capture_git_state(self.runner, unborn)
        self.assertTrue(empty_index.unborn)
        self.assertNotEqual(empty_index.fingerprint, staged.fingerprint)
        self.assertNotEqual(staged.fingerprint, edited.fingerprint)


class WorkspaceCheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.state = self.base / "state"
        self.clock = FakeClock()
        self.core = Core.open(self.state, clock=self.clock, recover_on_open=False)
        self.repository_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="feature",
            title="Checkpoint content",
            stage="implementing",
            next_action="run checks",
        )
        self.plan_id = make_plan(self.core, self.task_id)
        self.repo_path = init_git_repo(self.base / "repo")
        self.runner = Phase2Runner(fake_gh=object())
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _capture(self):
        return worktrees.capture_owned_workspace(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )

    def test_changed_checkpoint_survives_reopen_and_stales_evidence(self) -> None:
        first = self._capture()
        log_id = self.core.artifacts.put_bytes(b"passed\n", media_type="text/plain")
        check_id = evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            name="acceptance",
            kind="acceptance",
            status="passed",
            commands=["python3 -m unittest"],
            exit_code=0,
            log_artifact_id=log_id,
            subject_fingerprint=first.fingerprint,
        )
        review_id = reviews.create_review(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=first.fingerprint,
        )
        (self.repo_path / "code.py").write_text("VALUE = 2\n", encoding="utf-8")
        second = self._capture()
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        check = self.core.store.one("SELECT * FROM checks WHERE id = ?", (check_id,))
        review = self.core.store.one("SELECT * FROM reviews WHERE id = ?", (review_id,))
        self.assertEqual(check["status"], "stale")
        self.assertEqual(review["status"], "stale")
        self.core.close()
        self.core = Core.open(self.state, clock=self.clock, recover_on_open=False)
        row = latest_workspace(self.core.store, self.task_id)
        self.assertEqual(row["fingerprint"], second.fingerprint)
        self.assertEqual(row["tracked_diff_hash"], second.tracked_diff_hash)
        self.assertEqual(row["index_diff_hash"], second.index_diff_hash)
        self.assertEqual(int(row["checkpoint_version"]), 2)
        self.assertEqual(int(row["content_complete"]), 1)
        check = self.core.store.one("SELECT * FROM checks WHERE id = ?", (check_id,))
        self.assertEqual(check["status"], "stale")

    def test_record_workspace_rejects_content_free_checkpoint(self) -> None:
        with self.assertRaises(ValidationError):
            record_workspace(
                self.core.store,
                task_id=self.task_id,
                path=str(self.repo_path),
                base_sha="a" * 40,
                head_sha="b" * 40,
                untracked_fingerprint="untracked",
                environment_fingerprint="env",
            )


class CheckConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.core = Core.open(self.base / "state", clock=self.clock, recover_on_open=False)
        self.repository_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="feature",
            title="Check configuration",
            stage="implementing",
            next_action="run checks",
        )
        self.plan_id = make_plan(self.core, self.task_id)
        self.repo_path = init_git_repo(self.base / "repo")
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

    def _definition(self, name, command, **kwargs):
        return check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name=name,
            kind="acceptance",
            command=command,
            timeout_seconds=kwargs.pop("timeout_seconds", 30),
            **kwargs,
        )

    def _run(self, name, **kwargs):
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
            **kwargs,
        )

    def _metadata(self, check_id):
        row = self.core.store.one(
            "SELECT metadata_json FROM checks WHERE id = ?", (check_id,)
        )
        return json.loads(row["metadata_json"])

    def test_dirty_tracked_edit_during_check_is_stale(self) -> None:
        (self.repo_path / "code.py").write_text("VALUE = 2\n", encoding="utf-8")
        self._definition(
            "mutates-dirty",
            ["python3", "-c", "open('code.py','w').write('VALUE = 3\\n')"],
        )
        result = self._run("mutates-dirty")
        metadata = self._metadata(result.check_id)
        self.assertEqual(result.status, "stale")
        self.assertTrue(result.changed)
        self.assertNotEqual(
            metadata["before_fingerprint"], metadata["after_fingerprint"]
        )

    def test_unconfirmed_descendants_prevent_certification(self) -> None:
        self.runner = UnconfirmedDescendantRunner(self.runner)
        self._definition("unconfirmed-descendant", ["python3", "-c", "pass"])
        result = self._run("unconfirmed-descendant")
        self.assertEqual(result.status, "stale")
        self.assertFalse(result.descendants_stopped)
        metadata = self._metadata(result.check_id)
        self.assertFalse(metadata["descendants_stopped"])
        row = self.core.store.one(
            "SELECT status, status_reason FROM checks WHERE id = ?",
            (result.check_id,),
        )
        self.assertEqual(row["status"], "stale")
        self.assertIn("descendant", row["status_reason"])

    def test_custom_environment_is_hashed_without_breaking_workspace_match(self) -> None:
        command = ["python3", "-c", "import os; print(os.environ.get('PC_FLAG', ''))"]
        self._definition("env-check", command, environment={"PC_FLAG": "one"})
        result = self._run("env-check")
        metadata = self._metadata(result.check_id)
        publication_state = capture_git_state(self.runner, self.repo_path)
        self.assertEqual(result.fingerprint, publication_state.fingerprint)
        self.assertIn("PC_FLAG", metadata["execution_environment_override_keys"])
        self.assertTrue(metadata["execution_environment_override_fingerprint"])
        self.assertNotIn('"PC_FLAG": "one"', json.dumps(metadata))
        first_override = metadata["execution_environment_override_fingerprint"]
        self._definition("env-check", command, environment={"PC_FLAG": "two"})
        old = self.core.store.one("SELECT * FROM checks WHERE id = ?", (result.check_id,))
        self.assertEqual(old["status"], "stale")
        second = self._run("env-check")
        second_metadata = self._metadata(second.check_id)
        self.assertNotEqual(
            first_override,
            second_metadata["execution_environment_override_fingerprint"],
        )


if __name__ == "__main__":
    unittest.main()
