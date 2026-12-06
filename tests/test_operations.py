from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import leases, operation_recovery, operations
from pearcontrib.attempts import start_attempt
from pearcontrib.errors import (
    AuthorizationError,
    BudgetExceeded,
    ConflictError,
    IdempotencyConflict,
    StaleLease,
    UnknownOperationError,
)
from pearcontrib.service import Core
from support import (
    FakeClock,
    make_grant,
    make_lease,
    make_plan,
    make_repository,
    make_task,
    make_workspace,
)


class FakeRemote:
    """A stand-in for the phase-2 GitHub adapter."""

    def __init__(self) -> None:
        self.calls = 0
        self.receipts: list[dict] = []

    def create_pull_request(self, payload: dict) -> dict:
        self.calls += 1
        receipt = {"remote_id": "pr-1", "payload": payload}
        self.receipts.append(receipt)
        return receipt


class OperationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.core = Core.open(Path(self.temporary.name) / "state", clock=self.clock)
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(
            self.core, self.repository_id, stage="publishing", next_action="publish"
        )
        self.plan_id = make_plan(self.core, self.task_id)
        self.fingerprint = make_workspace(self.core, self.task_id).fingerprint
        self.grant_id = make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            actions=("create_pr",),
            subject_fingerprint=self.fingerprint,
        )
        self.leases = make_lease(self.core, self.task_id)
        self.task_lease = self.leases[f"task:{self.task_id}"]
        self.remote = FakeRemote()

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def prepare(self, key: str = "idem-1", payload: dict | None = None, target: str = "acme/widget#1", max_attempts: int = 3):
        return operations.prepare_operation(
            self.core.store,
            self.core.authorizer,
            identity="alice",
            task_id=self.task_id,
            action="create_pr",
            target=target,
            payload=payload or {"title": "Fix widget"},
            idempotency_key=key,
            lease=self.task_lease.ref,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
            max_attempts=max_attempts,
        )

    def test_idempotency_key_reuse_rejects_different_effect(self) -> None:
        first = self.prepare()
        self.assertEqual(first, self.prepare())
        with self.assertRaises(IdempotencyConflict):
            self.prepare(payload={"title": "Different"})
        with self.assertRaises(IdempotencyConflict):
            self.prepare(target="acme/widget#2")
        with self.assertRaises(IdempotencyConflict):
            operations.prepare_operation(
                self.core.store,
                self.core.authorizer,
                identity="alice",
                task_id=self.task_id,
                action="comment",
                target="acme/widget#1",
                payload={"title": "Fix widget"},
                idempotency_key="idem-1",
                lease=self.task_lease.ref,
                plan_id=self.plan_id,
                subject_fingerprint=self.fingerprint,
            )

    def test_unknown_effect_is_never_replayed_until_reconciled(self) -> None:
        operation_id = self.prepare()
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=self.task_lease.ref,
        )
        receipt = self.remote.create_pull_request({"title": "Fix widget"})
        self.assertEqual(self.remote.calls, 1)
        operation_recovery.mark_operation_unknown(
            self.core.store, operation_id, "process interrupted after dispatch"
        )
        with self.assertRaises(UnknownOperationError):
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=self.task_lease.ref,
            )
        self.assertEqual(self.remote.calls, 1)

        operation_recovery.reconcile_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            receipt=receipt,
            resolution="remote succeeded",
        )
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"], "reconciled"
        )
        pending = self.core.store.one(
            """
            SELECT COUNT(*) AS n FROM reconciliation_items
             WHERE kind = 'operation' AND reference_id = ? AND resolved_at IS NULL
            """,
            (operation_id,),
        )
        self.assertEqual(int(pending["n"]), 0)
        with self.assertRaises(ConflictError):
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=self.task_lease.ref,
            )
        self.assertEqual(self.remote.calls, 1)

    def test_authorization_is_rechecked_at_start(self) -> None:
        operation_id = self.prepare()
        self.core.authorizer.revoke(self.grant_id)
        with self.assertRaises(AuthorizationError):
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=self.task_lease.ref,
            )
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"], "prepared"
        )

    def test_authorization_is_rechecked_at_receipt(self) -> None:
        operation_id = self.prepare()
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=self.task_lease.ref,
        )
        self.core.authorizer.revoke(self.grant_id)
        with self.assertRaises(AuthorizationError):
            operations.complete_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=self.task_lease.ref,
                receipt={"remote_id": "pr-1"},
            )
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"], "running"
        )

    def test_receipt_requires_the_original_lease_generation(self) -> None:
        operation_id = self.prepare()
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=self.task_lease.ref,
        )
        leases.release(self.core.store, self.task_lease.ref)
        with self.assertRaises(StaleLease):
            operations.complete_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=self.task_lease.ref,
                receipt={"remote_id": "pr-1"},
            )
        replacement = leases.acquire(
            self.core.store, f"task:{self.task_id}", "worker-b", 60
        )
        with self.assertRaises(StaleLease):
            operations.complete_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=replacement.ref,
                receipt={"remote_id": "pr-1"},
            )

    def test_expired_operation_becomes_unknown_on_recovery(self) -> None:
        leases.release(self.core.store, self.task_lease.ref)
        leases.release(self.core.store, self.leases["heavy-worker"].ref)
        short_work = leases.acquire_work_leases(
            self.core.store, self.task_id, "worker-short", 5
        )
        short_lease = next(
            lease for lease in short_work if lease.resource == f"task:{self.task_id}"
        )
        operation_id = operations.prepare_operation(
            self.core.store,
            self.core.authorizer,
            identity="alice",
            task_id=self.task_id,
            action="create_pr",
            target="acme/widget#1",
            payload={"title": "Fix widget"},
            idempotency_key="recovery-key",
            lease=short_lease.ref,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
        )
        attempt_id = start_attempt(
            self.core.store,
            self.task_id,
            short_lease.ref,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
        )
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=short_lease.ref,
        )
        self.clock.advance(6)
        report = self.core.recover()
        self.assertIn(operation_id, report.unknown_operations)
        self.assertIn(attempt_id, report.interrupted_attempts)
        self.assertGreaterEqual(report.pending_reconciliations, 2)
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"], "unknown"
        )
        attempt = self.core.store.one(
            "SELECT * FROM execution_attempts WHERE id = ?", (attempt_id,)
        )
        self.assertEqual(attempt["status"], "interrupted")
        replacement = leases.acquire_work_leases(
            self.core.store, self.task_id, "worker-new", 60
        )
        replacement_task_lease = next(
            lease for lease in replacement if lease.resource == f"task:{self.task_id}"
        )
        with self.assertRaises(UnknownOperationError):
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=replacement_task_lease.ref,
            )

    def test_operation_attempts_are_bounded(self) -> None:
        operation_id = self.prepare("bounded-key", max_attempts=1)
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=self.task_lease.ref,
        )
        operations.fail_operation(
            self.core.store,
            operation_id,
            lease=self.task_lease.ref,
            error="remote rejected before effect",
        )
        with self.assertRaises(BudgetExceeded):
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=self.task_lease.ref,
            )

    def test_running_operation_with_active_lease_is_not_flagged(self) -> None:
        operation_id = self.prepare("active-key")
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=self.task_lease.ref,
        )
        report = self.core.recover()
        self.assertNotIn(operation_id, report.unknown_operations)
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"], "running"
        )


if __name__ == "__main__":
    unittest.main()
