from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import cli, cli_actions3, forks, leases, operations
from pearcontrib.errors import AuthorizationError, PublicationBlocked, ValidationError
from pearcontrib.github import GhClient
from pearcontrib.service import Core
from pearcontrib.tasks import create_task
from phase2_support import FakeGh, Phase2Runner
from support import FakeClock, make_grant, make_repository


class ForkIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.core = Core.open(
            self.base / "state", clock=FakeClock(), recover_on_open=False
        )
        self.repository_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="feature",
            title="Fork identity",
            stage="implementing",
            next_action="implement",
        )
        self.fake = FakeGh()
        self.gh = GhClient(Phase2Runner(self.fake))
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            identity="alice",
            actions=("fork",),
        )

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _lease(self):
        held = leases.acquire_work_leases(self.core.store, self.task_id, "alice", 300)
        task_lease = next(
            lease.ref for lease in held if lease.resource == f"task:{self.task_id}"
        )
        return held, task_lease

    def _lease_for(self, owner):
        held = leases.acquire_work_leases(self.core.store, self.task_id, owner, 300)
        task_lease = next(
            lease.ref for lease in held if lease.resource == f"task:{self.task_id}"
        )
        return held, task_lease

    def _release(self, held):
        for lease in held:
            try:
                leases.release(self.core.store, lease.ref)
            except Exception:
                pass

    def test_unrelated_upstream_override_does_not_post(self) -> None:
        held, task_lease = self._lease()
        try:
            with self.assertRaises(ValidationError):
                forks.fork_repository(
                    self.core,
                    self.gh,
                    task_id=self.task_id,
                    identity="alice",
                    lease=task_lease,
                    owner="unrelated",
                    name="other",
                )
            self.assertEqual(self.fake.fork_calls, 0)
        finally:
            self._release(held)

    def test_changed_remote_login_does_not_post(self) -> None:
        self.fake.login = "bob"
        held, task_lease = self._lease()
        try:
            with self.assertRaises(AuthorizationError):
                forks.fork_repository(
                    self.core,
                    self.gh,
                    task_id=self.task_id,
                    identity="alice",
                    lease=task_lease,
                )
            self.assertEqual(self.fake.fork_calls, 0)
        finally:
            self._release(held)

    def test_malformed_returned_fork_identity_marks_operation_unknown(self) -> None:
        self.fake.fork_full_name = "mallory/widget"
        held, task_lease = self._lease()
        try:
            with self.assertRaises(PublicationBlocked):
                forks.fork_repository(
                    self.core,
                    self.gh,
                    task_id=self.task_id,
                    identity="alice",
                    lease=task_lease,
                )
            self.assertEqual(self.fake.fork_calls, 1)
            operation = self.core.store.one(
                "SELECT * FROM operations WHERE task_id = ? AND action = 'fork'",
                (self.task_id,),
            )
            self.assertEqual(operation["state"], "unknown")
        finally:
            self._release(held)

    def test_same_account_retry_does_not_repeat_fork_write(self) -> None:
        held, task_lease = self._lease()
        try:
            first = forks.fork_repository(
                self.core,
                self.gh,
                task_id=self.task_id,
                identity="alice",
                lease=task_lease,
            )
            second = forks.fork_repository(
                self.core,
                self.gh,
                task_id=self.task_id,
                identity="alice",
                lease=task_lease,
            )
        finally:
            self._release(held)
        self.assertEqual(self.fake.fork_calls, 1)
        self.assertEqual(
            first["fork"]["full_name"], second["fork"]["full_name"]
        )
        self.assertEqual(first["operation_id"], second["operation_id"])

    def test_two_accounts_get_distinct_fork_receipts(self) -> None:
        held, task_lease = self._lease()
        try:
            alice = forks.fork_repository(
                self.core,
                self.gh,
                task_id=self.task_id,
                identity="alice",
                lease=task_lease,
            )
        finally:
            self._release(held)
        self.fake.login = "bob"
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            identity="bob",
            actions=("fork",),
        )
        held, task_lease = self._lease_for("bob")
        try:
            bob = forks.fork_repository(
                self.core,
                self.gh,
                task_id=self.task_id,
                identity="bob",
                lease=task_lease,
            )
        finally:
            self._release(held)
        self.assertEqual(self.fake.fork_calls, 2)
        self.assertEqual(alice["fork"]["full_name"], "alice/widget")
        self.assertEqual(bob["fork"]["full_name"], "bob/widget")
        self.assertNotEqual(alice["operation_id"], bob["operation_id"])

    def test_legacy_same_account_receipt_is_reused_without_write(self) -> None:
        held, task_lease = self._lease()
        try:
            legacy_id = operations.prepare_operation(
                self.core.store,
                self.core.authorizer,
                identity="alice",
                task_id=self.task_id,
                action="fork",
                target="acme/widget",
                payload={
                    "operation": "fork",
                    "upstream_owner": "acme",
                    "upstream_name": "widget",
                },
                idempotency_key="fork:legacy-alice-widget",
                lease=task_lease,
                plan_id=None,
                subject_fingerprint=None,
                actor="test",
            )
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                legacy_id,
                identity="alice",
                lease=task_lease,
                actor="test",
            )
            operations.complete_operation(
                self.core.store,
                self.core.authorizer,
                legacy_id,
                identity="alice",
                lease=task_lease,
                receipt={"owner": "alice", "name": "widget", "full_name": "alice/widget"},
                actor="test",
            )
            result = forks.fork_repository(
                self.core,
                self.gh,
                task_id=self.task_id,
                identity="alice",
                lease=task_lease,
            )
        finally:
            self._release(held)
        self.assertEqual(self.fake.fork_calls, 0)
        self.assertEqual(result["operation_id"], legacy_id)
        self.assertEqual(result["fork"]["full_name"], "alice/widget")

    def test_legacy_malformed_succeeded_receipt_is_not_replayed(self) -> None:
        held, task_lease = self._lease()
        try:
            legacy_id = operations.prepare_operation(
                self.core.store,
                self.core.authorizer,
                identity="alice",
                task_id=self.task_id,
                action="fork",
                target="acme/widget",
                payload={"operation": "fork", "upstream_name": "widget"},
                idempotency_key="fork:legacy-malformed",
                lease=task_lease,
                plan_id=None,
                subject_fingerprint=None,
                actor="test",
            )
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                legacy_id,
                identity="alice",
                lease=task_lease,
                actor="test",
            )
            operations.complete_operation(
                self.core.store,
                self.core.authorizer,
                legacy_id,
                identity="alice",
                lease=task_lease,
                receipt={"full_name": "not-a-valid-identity"},
                actor="test",
            )
            with self.assertRaises(PublicationBlocked):
                forks.fork_repository(
                    self.core,
                    self.gh,
                    task_id=self.task_id,
                    identity="alice",
                    lease=task_lease,
                )
        finally:
            self._release(held)
        self.assertEqual(self.fake.fork_calls, 0)

    def test_cli_upstream_override_does_not_post(self) -> None:
        args = cli._parser().parse_args(
            [
                "fork",
                self.task_id,
                "--identity",
                "alice",
                "--owner",
                "alice",
                "--upstream-owner",
                "unrelated",
                "--upstream-name",
                "other",
            ]
        )
        with self.assertRaises(ValidationError):
            cli_actions3.fork_create(self.core, args, gh=self.gh)
        self.assertEqual(self.fake.fork_calls, 0)
        self.assertEqual(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM operations WHERE task_id = ?", (self.task_id,)
            ),
            0,
        )

    def test_dry_run_is_read_only(self) -> None:
        result = forks.fork_repository(
            self.core,
            self.gh,
            task_id=self.task_id,
            identity="alice",
            lease=None,
            dry_run=True,
        )
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["remote_effect"])
        self.assertEqual(result["target"], "acme/widget")
        self.assertEqual(self.fake.fork_calls, 0)
        self.assertEqual(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM operations WHERE task_id = ?",
                (self.task_id,),
            ),
            0,
        )
        self.assertEqual(
            self.core.store.scalar("SELECT COUNT(*) FROM resource_leases"), 0
        )


if __name__ == "__main__":
    unittest.main()
