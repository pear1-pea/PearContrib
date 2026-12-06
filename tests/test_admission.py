from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import admission, leases
from pearcontrib.attempts import start_attempt
from pearcontrib.errors import (
    LeaseError,
    LeaseExpired,
    ReconciliationRequired,
    StaleLease,
    ValidationError,
)
from pearcontrib.service import Core
from pearcontrib.tasks import get_task, update_task
from support import FakeClock, make_repository, make_task


def work_leases(core: Core, task_id: str, owner: str, ttl: int):
    acquired = leases.acquire_work_leases(core.store, task_id, owner, ttl)
    return {lease.resource: lease for lease in acquired}


class AdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "state"
        self.clock = FakeClock()
        self.core = Core.open(self.root, clock=self.clock, recover_on_open=False)
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(
            self.core, self.repository_id, stage="investigating"
        )

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _expire_old_work(self, owner: str = "old-worker"):
        old = work_leases(self.core, self.task_id, owner, 1)
        self.clock.advance(2)
        new = work_leases(self.core, self.task_id, "new-worker", 60)
        return old, new

    def _confirm_all(self, old: dict, confirmed_by: str = "operator") -> None:
        for lease in old.values():
            admission.confirm_lease_stopped(
                self.core.store,
                lease.id,
                confirmed_by=confirmed_by,
                evidence="process inspected and absent",
            )

    def test_new_attempt_is_blocked_until_explicit_confirmation(self) -> None:
        old, new = self._expire_old_work()
        task_lease = new[f"task:{self.task_id}"]
        pending = admission.unresolved_lease_reconciliations(
            self.core.store, [f"task:{self.task_id}", admission.HEAVY_RESOURCE]
        )
        self.assertEqual(len(pending), 2)
        with self.assertRaises(ReconciliationRequired):
            start_attempt(self.core.store, self.task_id, task_lease.ref)
        self.assertEqual(
            int(
                self.core.store.one(
                    "SELECT attempts_used FROM tasks WHERE id = ?", (self.task_id,)
                )["attempts_used"]
            ),
            0,
        )
        self.assertEqual(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM execution_attempts WHERE task_id = ?",
                (self.task_id,),
            ),
            0,
        )

        # Reacquisition never resolves the old owner's items.
        self.assertEqual(
            len(
                admission.unresolved_lease_reconciliations(
                    self.core.store,
                    [f"task:{self.task_id}", admission.HEAVY_RESOURCE],
                )
            ),
            2,
        )
        self._confirm_all(old)
        attempt_id = start_attempt(self.core.store, self.task_id, task_lease.ref)
        self.assertTrue(attempt_id.startswith("attempt_"))

    def test_pending_reconciliation_survives_reopen(self) -> None:
        old, new = self._expire_old_work()
        task_lease = new[f"task:{self.task_id}"]
        self.core.close()
        self.core = Core.open(self.root, clock=self.clock)
        with self.assertRaises(ReconciliationRequired):
            start_attempt(self.core.store, self.task_id, task_lease.ref)
        self._confirm_all(old)
        start_attempt(self.core.store, self.task_id, task_lease.ref)

    def test_confirmation_before_reacquisition_is_durable(self) -> None:
        old = work_leases(self.core, self.task_id, "old-worker", 1)
        self.clock.advance(2)
        for lease in old.values():
            resolved = admission.confirm_lease_stopped(
                self.core.store,
                lease.id,
                confirmed_by="operator",
                evidence="process confirmed absent before reacquisition",
            )
            self.assertEqual(resolved, 1)
        new = work_leases(self.core, self.task_id, "new-worker", 60)
        self.assertEqual(
            admission.unresolved_lease_reconciliations(
                self.core.store,
                [f"task:{self.task_id}", admission.HEAVY_RESOURCE],
            ),
            [],
        )
        attempt_id = start_attempt(
            self.core.store,
            self.task_id,
            new[f"task:{self.task_id}"].ref,
        )
        self.assertTrue(attempt_id.startswith("attempt_"))

    def test_release_and_reacquire_does_not_bypass_old_owner(self) -> None:
        old, new = self._expire_old_work()
        for lease in new.values():
            leases.release(self.core.store, lease.ref)
        reacquired = work_leases(self.core, self.task_id, "third-worker", 60)
        self.assertEqual(
            len(
                admission.unresolved_lease_reconciliations(
                    self.core.store,
                    [f"task:{self.task_id}", admission.HEAVY_RESOURCE],
                )
            ),
            2,
        )
        with self.assertRaises(ReconciliationRequired):
            start_attempt(
                self.core.store,
                self.task_id,
                reacquired[f"task:{self.task_id}"].ref,
            )
        self._confirm_all(old)
        start_attempt(
            self.core.store, self.task_id, reacquired[f"task:{self.task_id}"].ref
        )

    def test_acquire_many_has_the_same_durable_gate(self) -> None:
        task_resource = f"task:{self.task_id}"
        old = {
            lease.resource: lease
            for lease in leases.acquire_many(
                self.core.store,
                [admission.HEAVY_RESOURCE, task_resource],
                "old-worker",
                1,
            )
        }
        self.clock.advance(2)
        new = {
            lease.resource: lease
            for lease in leases.acquire_many(
                self.core.store,
                [admission.HEAVY_RESOURCE, task_resource],
                "new-worker",
                60,
            )
        }
        with self.assertRaises(ReconciliationRequired):
            start_attempt(self.core.store, self.task_id, new[task_resource].ref)
        self._confirm_all(old)
        start_attempt(self.core.store, self.task_id, new[task_resource].ref)

    def test_unrelated_task_reconciliation_does_not_block_this_task(self) -> None:
        other_task = make_task(
            self.core, self.repository_id, stage="investigating", title="Other task"
        )
        other_resource = f"task:{other_task}"
        leases.acquire_many(self.core.store, [other_resource], "old-other", 1)
        self.clock.advance(2)
        leases.expire_due(self.core.store)
        current = work_leases(self.core, self.task_id, "worker", 60)
        attempt_id = start_attempt(
            self.core.store, self.task_id, current[f"task:{self.task_id}"].ref
        )
        self.assertTrue(attempt_id.startswith("attempt_"))
        pending = admission.unresolved_lease_reconciliations(
            self.core.store, [other_resource]
        )
        self.assertEqual(len(pending), 1)

    def test_holding_unrelated_resource_does_not_admit_task_work(self) -> None:
        other_task = make_task(
            self.core, self.repository_id, stage="investigating", title="Other task"
        )
        other = work_leases(self.core, other_task, "worker", 60)
        with self.assertRaises(LeaseError):
            start_attempt(
                self.core.store,
                self.task_id,
                other[f"task:{other_task}"].ref,
            )
        with self.assertRaises(LeaseError):
            update_task(
                self.core.store,
                self.task_id,
                next_action="wrong resource",
                lease=other[admission.HEAVY_RESOURCE].ref,
            )

    def test_stale_or_expired_task_fence_is_rejected_inside_admission(self) -> None:
        old, new = self._expire_old_work()
        with self.assertRaises(LeaseExpired):
            start_attempt(
                self.core.store,
                self.task_id,
                old[f"task:{self.task_id}"].ref,
            )
        self.assertTrue(
            admission.unresolved_lease_reconciliations(
                self.core.store, [f"task:{self.task_id}"]
            )
        )
        self.assertTrue(new[f"task:{self.task_id}"].reconciliation_required)

    def test_stale_generation_is_rejected_inside_attempt_admission(self) -> None:
        first = work_leases(self.core, self.task_id, "worker-a", 60)
        for lease in first.values():
            leases.release(self.core.store, lease.ref)
        second = work_leases(self.core, self.task_id, "worker-b", 60)
        with self.assertRaises(StaleLease):
            start_attempt(
                self.core.store,
                self.task_id,
                first[f"task:{self.task_id}"].ref,
            )
        attempt_id = start_attempt(
            self.core.store, self.task_id, second[f"task:{self.task_id}"].ref
        )
        self.assertTrue(attempt_id.startswith("attempt_"))

    def test_task_mutation_is_scoped_to_task_confirmation(self) -> None:
        old, new = self._expire_old_work()
        task_lease = new[f"task:{self.task_id}"].ref
        with self.assertRaises(ReconciliationRequired):
            update_task(
                self.core.store,
                self.task_id,
                next_action="mutate under unknown task owner",
                lease=task_lease,
            )
        admission.confirm_lease_stopped(
            self.core.store,
            old[f"task:{self.task_id}"].id,
            confirmed_by="operator",
            evidence="task process confirmed absent",
        )
        update_task(
            self.core.store,
            self.task_id,
            next_action="task mutation now admitted",
            lease=task_lease,
        )
        self.assertEqual(
            get_task(self.core.store, self.task_id)["next_action"],
            "task mutation now admitted",
        )
        # The unresolved heavy-worker owner still blocks actual work.
        with self.assertRaises(ReconciliationRequired):
            start_attempt(self.core.store, self.task_id, task_lease)

    def test_lease_reconciliation_cannot_be_resolved_without_confirmation(self) -> None:
        old, _new = self._expire_old_work()
        item = admission.unresolved_lease_reconciliations(
            self.core.store, [admission.HEAVY_RESOURCE]
        )[0]
        with self.assertRaises(ValidationError):
            leases.resolve_reconciliation(self.core.store, item["id"], "legacy shortcut")
        with self.assertRaises(ValidationError):
            admission.confirm_lease_stopped(
                self.core.store,
                old[admission.HEAVY_RESOURCE].id,
                confirmed_by="operator",
                evidence="   ",
            )
        self.assertEqual(
            len(
                admission.unresolved_lease_reconciliations(
                    self.core.store,
                    [f"task:{self.task_id}", admission.HEAVY_RESOURCE],
                )
            ),
            2,
        )


if __name__ == "__main__":
    unittest.main()
