from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import admission, leases, operations
from pearcontrib.errors import LeaseError, ReconciliationRequired
from pearcontrib.service import Core
from support import (
    FakeClock,
    make_grant,
    make_plan,
    make_repository,
    make_task,
    make_workspace,
)


def work_leases(core: Core, task_id: str, owner: str, ttl: int):
    acquired = leases.acquire_work_leases(core.store, task_id, owner, ttl)
    return {lease.resource: lease for lease in acquired}


class OperationAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.core = Core.open(
            Path(self.temporary.name) / "state",
            clock=self.clock,
            recover_on_open=False,
        )
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(
            self.core, self.repository_id, stage="publishing", next_action="publish"
        )
        self.plan_id = make_plan(self.core, self.task_id)
        self.fingerprint = make_workspace(self.core, self.task_id).fingerprint
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            actions=("create_pr",),
            subject_fingerprint=self.fingerprint,
        )

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_operation_start_requires_confirmed_old_owner(self) -> None:
        old = work_leases(self.core, self.task_id, "old-worker", 1)
        operation_id = operations.prepare_operation(
            self.core.store,
            self.core.authorizer,
            identity="alice",
            task_id=self.task_id,
            action="create_pr",
            target="acme/widget#1",
            payload={"title": "Fix widget"},
            idempotency_key="admission-operation",
            lease=old[f"task:{self.task_id}"].ref,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
        )
        self.clock.advance(2)
        new = work_leases(self.core, self.task_id, "new-worker", 60)
        new_task = new[f"task:{self.task_id}"].ref
        with self.assertRaises(ReconciliationRequired):
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=new_task,
            )
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"],
            "prepared",
        )
        for lease in old.values():
            admission.confirm_lease_stopped(
                self.core.store,
                lease.id,
                confirmed_by="operator",
                evidence="remote worker confirmed stopped",
            )
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=new_task,
        )
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"],
            "running",
        )

    def test_operation_start_rejects_unrelated_task_resource(self) -> None:
        current = work_leases(self.core, self.task_id, "worker", 60)
        operation_id = operations.prepare_operation(
            self.core.store,
            self.core.authorizer,
            identity="alice",
            task_id=self.task_id,
            action="create_pr",
            target="acme/widget#1",
            payload={"title": "Fix widget"},
            idempotency_key="resource-operation",
            lease=current[f"task:{self.task_id}"].ref,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
        )
        other_task = make_task(
            self.core, self.repository_id, stage="investigating", title="Other"
        )
        # Release the current pair so another worker can hold a different task.
        for lease in current.values():
            leases.release(self.core.store, lease.ref)
        other = work_leases(self.core, other_task, "other-worker", 60)
        with self.assertRaises(LeaseError):
            operations.start_operation(
                self.core.store,
                self.core.authorizer,
                operation_id,
                identity="alice",
                lease=other[f"task:{other_task}"].ref,
            )
        self.assertEqual(
            operations.get_operation(self.core.store, operation_id)["state"],
            "prepared",
        )


if __name__ == "__main__":
    unittest.main()
