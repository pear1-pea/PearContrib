from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import admission, leases
from pearcontrib.errors import LeaseConflict, LeaseExpired, StaleLease
from pearcontrib.service import Core
from pearcontrib.tasks import get_task, update_task
from support import FakeClock, make_lease, make_repository, make_task, open_core


class LeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "state"
        self.clock = FakeClock()
        self.core = Core.open(self.root, clock=self.clock, recover_on_open=False)
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(self.core, self.repository_id, stage="implementing")

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_two_connections_compete_and_only_one_wins(self) -> None:
        other = open_core(self.root, self.clock)
        try:
            first = leases.acquire(self.core.store, "heavy-worker", "worker-a", 60)
            with self.assertRaises(LeaseConflict):
                leases.acquire(other.store, "heavy-worker", "worker-b", 60)
            self.assertEqual(first.generation, 1)
            self.assertIsNotNone(
                self.core.store.one(
                    "SELECT * FROM resource_leases WHERE resource='heavy-worker' AND status='active'"
                )
            )
        finally:
            other.close()

    def test_expired_lease_requires_reconciliation_before_reuse(self) -> None:
        first = leases.acquire(self.core.store, "heavy-worker", "worker-a", 10)
        self.clock.advance(11)
        second = leases.acquire(self.core.store, "heavy-worker", "worker-b", 60)
        self.assertEqual(second.generation, first.generation + 1)
        self.assertTrue(second.reconciliation_required)
        self.assertEqual(second.previous_lease_id, first.id)
        pending = admission.pending_reconciliations(self.core.store)
        self.assertTrue(any(item["reference_id"] == first.id for item in pending))
        lease_item = next(item for item in pending if item["reference_id"] == first.id)
        resolved = admission.confirm_lease_stopped(
            self.core.store,
            first.id,
            confirmed_by="operator",
            evidence="process pid 4242 is gone",
        )
        self.assertEqual(resolved, 1)
        confirmed = self.core.store.one(
            "SELECT * FROM reconciliation_items WHERE id = ?", (lease_item["id"],)
        )
        self.assertEqual(confirmed["resolution"], "confirmed_stopped")
        self.assertIn("pid 4242", confirmed["metadata_json"])
        self.assertFalse(
            any(
                item["reference_id"] == first.id
                for item in admission.pending_reconciliations(self.core.store)
            )
        )
        old = leases.get_lease(self.core.store, first.id)
        self.assertEqual(old["status"], "expired")
        with self.assertRaises(LeaseExpired):
            leases.validate_lease(self.core.store, first.ref)
        with self.assertRaises(LeaseConflict):
            leases.acquire(self.core.store, "heavy-worker", "worker-c", 60)

    def test_stale_generation_is_rejected_everywhere(self) -> None:
        resource = f"task:{self.task_id}"
        leases.ensure_resource(self.core.store, resource)
        first = leases.acquire(self.core.store, resource, "worker-a", 60)
        leases.release(self.core.store, first.ref)
        second = leases.acquire(self.core.store, resource, "worker-b", 60)
        self.assertEqual(second.generation, 2)
        with self.assertRaises(StaleLease):
            leases.validate_lease(self.core.store, first.ref)
        with self.assertRaises(StaleLease):
            leases.heartbeat(self.core.store, first.ref, 60)
        with self.assertRaises(StaleLease):
            update_task(
                self.core.store,
                self.task_id,
                next_action="old worker writes",
                lease=first.ref,
            )
        update_task(
            self.core.store,
            self.task_id,
            next_action="new worker writes",
            lease=second.ref,
        )
        self.assertEqual(
            get_task(self.core.store, self.task_id)["next_action"], "new worker writes"
        )

    def test_expired_worker_cannot_update_task_state(self) -> None:
        acquired = make_lease(self.core, self.task_id, ttl=10)
        task_lease = acquired[f"task:{self.task_id}"]
        self.clock.advance(11)
        with self.assertRaises(LeaseExpired):
            update_task(
                self.core.store,
                self.task_id,
                next_action="expired write",
                lease=task_lease.ref,
            )
        self.assertNotEqual(
            get_task(self.core.store, self.task_id)["next_action"], "expired write"
        )

    def test_heartbeat_extends_and_release_frees(self) -> None:
        lease = leases.acquire(self.core.store, "heavy-worker", "worker", 10)
        self.clock.advance(5)
        renewed = leases.heartbeat(self.core.store, lease.ref, 30)
        self.clock.advance(20)
        self.assertEqual(leases.validate_lease(self.core.store, renewed.ref).id, lease.id)
        leases.release(self.core.store, renewed.ref)
        with self.assertRaises(StaleLease):
            leases.validate_lease(self.core.store, renewed.ref)
        replacement = leases.acquire(self.core.store, "heavy-worker", "worker-2", 30)
        self.assertFalse(replacement.reconciliation_required)

    def test_bundle_acquisition_is_atomic(self) -> None:
        first = make_lease(self.core, self.task_id, owner="worker-a")
        self.assertIn("heavy-worker", first)
        other_task = make_task(
            self.core, self.repository_id, stage="implementing", title="Other"
        )
        with self.assertRaises(LeaseConflict):
            make_lease(self.core, other_task, owner="worker-b")
        active_task_lease = self.core.store.one(
            "SELECT * FROM resource_leases WHERE resource = ? AND status='active'",
            (f"task:{other_task}",),
        )
        self.assertIsNone(active_task_lease)


if __name__ == "__main__":
    unittest.main()
