from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import bootstrap, forks, leases
from pearcontrib.github import GhClient
from pearcontrib.service import Core
from pearcontrib.subprocess_runner import SubprocessRunner
from pearcontrib.tasks import create_task
from phase2_support import FakeGh, Phase2Runner, init_git_repo
from support import FakeClock, make_grant, make_repository


class WorkspaceBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.core = Core.open(self.base / "state", clock=FakeClock(), recover_on_open=False)
        self.repository_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="feature",
            title="Prepare workspace",
            stage="implementing",
            next_action="prepare",
        )
        self.source = init_git_repo(self.base / "source")
        self.runner = SubprocessRunner()

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_local_clone_and_worktree_destinations_are_attested(self) -> None:
        clone = bootstrap.prepare_clone_destination(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repository_id,
            source_path=str(self.source),
            destination=str(self.base / "clone"),
            branch="contribution",
            base_ref="HEAD",
            owner="alice",
        )
        self.assertTrue(clone["attestation"]["attested"])
        destination = bootstrap.get_destination(self.core.store, self.task_id)
        self.assertEqual(destination["branch"], "contribution")

        worktree = bootstrap.prepare_worktree_destination(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repository_id,
            repository_path=str(self.source),
            destination=str(self.base / "worktree"),
            branch="contribution-worktree",
            base_ref="HEAD",
            owner="alice",
        )
        self.assertTrue(worktree["attestation"]["attested"])
        self.assertTrue(worktree["attestation"]["local_only"])

    def test_fork_is_a_durable_authorized_operation(self) -> None:
        fake = FakeGh()
        gh = GhClient(Phase2Runner(fake))
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            identity="alice",
            actions=("fork",),
        )
        held = leases.acquire_work_leases(
            self.core.store, self.task_id, "alice", 300
        )
        try:
            task_lease = next(
                lease.ref for lease in held
                if lease.resource == f"task:{self.task_id}"
            )
            result = forks.fork_repository(
                self.core,
                gh,
                task_id=self.task_id,
                identity="alice",
                lease=task_lease,
            )
        finally:
            for lease in held:
                try:
                    leases.release(self.core.store, lease.ref)
                except Exception:
                    pass
        self.assertEqual(result["fork"]["full_name"], "alice/widget")
        operation = self.core.store.one(
            "SELECT * FROM operations WHERE task_id = ? AND action = 'fork'",
            (self.task_id,),
        )
        self.assertEqual(operation["state"], "succeeded")

    def test_destination_change_invalidates_old_grants(self) -> None:
        bootstrap.record_destination(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            branch="one",
            workspace_path=str(self.source),
            metadata={"source_path": str(self.source)},
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            identity="alice",
            actions=("create_pr",),
        )
        bootstrap.record_destination(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            branch="two",
            workspace_path=str(self.source),
            metadata={"source_path": str(self.source)},
        )
        active = self.core.store.scalar(
            "SELECT COUNT(*) FROM grants WHERE task_id = ? AND revoked_at IS NULL",
            (self.task_id,),
        )
        self.assertEqual(active, 0)


if __name__ == "__main__":
    unittest.main()
