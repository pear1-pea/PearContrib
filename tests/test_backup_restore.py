from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from pearcontrib import operations, schema
from pearcontrib.backup import restore_backup
from pearcontrib.errors import BackupError
from pearcontrib.events import list_events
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


class BackupRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.root = self.base / "state"
        self.core = Core.open(self.root, clock=self.clock, recover_on_open=False)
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
        )
        leases = make_lease(self.core, self.task_id)
        self.task_lease = leases[f"task:{self.task_id}"]
        self.artifact_id = self.core.artifacts.put_bytes(
            b"durable log", media_type="text/plain"
        )

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _start_running_operation(self) -> str:
        operation_id = operations.prepare_operation(
            self.core.store,
            self.core.authorizer,
            identity="alice",
            task_id=self.task_id,
            action="create_pr",
            target="acme/widget#1",
            payload={"title": "Fix widget"},
            idempotency_key="backup-key",
            lease=self.task_lease.ref,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
        )
        operations.start_operation(
            self.core.store,
            self.core.authorizer,
            operation_id,
            identity="alice",
            lease=self.task_lease.ref,
        )
        return operation_id

    def test_restore_preserves_events_and_flags_interrupted_operation(self) -> None:
        operation_id = self._start_running_operation()
        events_before = list_events(self.core.store)
        backup = self.core.backup_now()
        self.assertTrue(self.core.backup.verify(backup.path)["ok"])
        self.assertEqual(backup.manifest["event_count"], len(events_before))

        # The old process is presumed gone only after its lease expires.
        self.clock.advance(3700)
        restored_root = self.base / "restored"
        restore_backup(backup.path, restored_root)
        restored = Core.open(restored_root, clock=self.clock, recover_on_open=True)
        try:
            self.assertEqual(
                int(restored.store.scalar("PRAGMA user_version")),
                schema.SCHEMA_VERSION,
            )
            self.assertEqual(restored.artifacts.read_bytes(self.artifact_id), b"durable log")
            operation = operations.get_operation(restored.store, operation_id)
            self.assertEqual(operation["state"], "unknown")
            self.assertGreaterEqual(restored.recovery_report.pending_reconciliations, 2)
            events_after = list_events(restored.store)
            after_by_id = {int(event["id"]): event for event in events_after}
            for event in events_before:
                preserved = after_by_id[int(event["id"])]
                self.assertEqual(preserved["event_type"], event["event_type"])
                self.assertEqual(preserved["payload_json"], event["payload_json"])
            self.assertGreater(len(events_after), len(events_before))
            self.assertTrue(restored.doctor()["ok"])
            self.assertGreater(restored.doctor()["pending_operations"], 0)
        finally:
            restored.close()

    def test_corrupt_backup_fails_verification_and_restore(self) -> None:
        backup = self.core.backup_now()
        self.assertTrue(self.core.backup.verify(backup.path)["ok"])
        connection = sqlite3.connect(str(backup.path / "state.db"))
        try:
            relative = connection.execute(
                "SELECT relative_path FROM artifacts LIMIT 1"
            ).fetchone()[0]
        finally:
            connection.close()
        (backup.path / "artifacts" / relative).write_bytes(b"corrupted")
        report = self.core.backup.verify(backup.path)
        self.assertFalse(report["ok"])
        self.assertTrue(any("artifact hash mismatch" in item for item in report["problems"]))
        target = self.base / "cannot-restore"
        with self.assertRaises(BackupError):
            restore_backup(backup.path, target)
        self.assertFalse(target.exists())

    def test_restore_refuses_nonempty_target(self) -> None:
        backup = self.core.backup_now()
        target = self.base / "occupied"
        target.mkdir()
        (target / "keep.txt").write_text("user data", encoding="utf-8")
        with self.assertRaises(BackupError):
            restore_backup(backup.path, target)
        self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"), "user data")


if __name__ == "__main__":
    unittest.main()
