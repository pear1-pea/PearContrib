from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from pearcontrib import attempts, leases, worker, worktrees
from pearcontrib.errors import BudgetExceeded, LeaseError, ValidationError
from pearcontrib.service import Core
from pearcontrib.subprocess_runner import SubprocessRunner
from pearcontrib.tasks import create_task, get_task, update_task
from pearcontrib.workspaces import latest_workspace
from phase2_support import init_git_repo
from support import FakeClock, make_grant, make_plan, make_repository

FAKE_WORKER = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time
receipt = os.environ.get("FAKE_WORKER_RECEIPT")
if receipt:
    pathlib.Path(receipt).write_text(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "pwd": os.environ.get("PWD"),
    }), encoding="utf-8")
mode = os.environ.get("FAKE_WORKER_MODE", "ok")
sid = "worker-session-1"
print(json.dumps({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}}))
if mode == "quota":
    print(json.dumps({"type": "error", "sessionID": sid, "error": {"type": "provider.quota", "message": "quota", "status": 402}}))
    sys.exit(0)
if mode == "sleep":
    time.sleep(30)
    sys.exit(0)
if mode == "write":
    pathlib.Path("worker-output.txt").write_text("worker edit", encoding="utf-8")
print(json.dumps({"type": "text", "sessionID": sid, "part": {"type": "text", "text": "done"}}))
'''


class WorkerDispatchTests(unittest.TestCase):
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
            title="Worker task",
            stage="implementing",
            next_action="implement",
        )
        self.plan_id = make_plan(self.core, self.task_id)
        self.repo_path = init_git_repo(self.base / "repo")
        self.runner = SubprocessRunner()
        worktrees.register_worktree(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )
        self.state = worktrees.capture_owned_workspace(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )
        for category in ("dedup", "policy"):
            self.core.store.execute(
                """
                INSERT INTO evidence(id, task_id, kind, category, statement, source,
                                     subject_fingerprint, observed_at, current,
                                     metadata_json)
                VALUES (?, ?, 'observation', ?, 'complete', 'test', ?, ?, 1, ?)
                """,
                (
                    f"ev_{category}",
                    self.task_id,
                    category,
                    self.state.fingerprint,
                    self.clock.iso(),
                    json.dumps({"complete": True, "outcome": "complete"}),
                ),
            )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("local_execute",),
        )
        self.executable = self.base / "fake-worker"
        self.executable.write_text(FAKE_WORKER, encoding="utf-8")
        self.executable.chmod(
            self.executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        self.receipt_path = self.base / "worker-receipt.json"

    def tearDown(self) -> None:
        os.environ.pop("FAKE_WORKER_MODE", None)
        os.environ.pop("FAKE_WORKER_RECEIPT", None)
        self.core.close()
        self.temporary.cleanup()

    def _dispatch(self, **kwargs):
        return worker.dispatch_task(
            self.core,
            self.runner,
            task_id=self.task_id,
            identity="alice",
            owner="alice",
            trusted_host=True,
            opencode_executable=str(self.executable),
            timeout=5.0,
            extra_env={
                "FAKE_WORKER_RECEIPT": str(self.receipt_path),
                "FAKE_WORKER_MODE": os.environ.get("FAKE_WORKER_MODE", "ok"),
            },
            **kwargs,
        )

    def test_worker_success_returns_to_review_without_certifying_checks(self) -> None:
        os.environ["FAKE_WORKER_MODE"] = "write"
        receipt = self._dispatch()
        self.assertTrue(receipt["completed"])
        self.assertEqual(receipt["model"], "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(receipt["session_id"], "worker-session-1")
        self.assertTrue(receipt["tokens_unknown"])
        self.assertTrue(receipt["cost_unknown"])
        self.assertTrue((self.repo_path / "worker-output.txt").is_file())
        task = get_task(self.core.store, self.task_id)
        self.assertEqual(task["stage"], "reviewing")
        self.assertEqual(task["execution_status"], "idle")
        attempt = self.core.store.one(
            "SELECT * FROM execution_attempts WHERE task_id = ?", (self.task_id,)
        )
        self.assertEqual(attempt["status"], "succeeded")
        self.assertEqual(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM checks WHERE task_id = ?", (self.task_id,)
            ),
            0,
        )
        session = self.core.store.one(
            "SELECT * FROM worker_sessions WHERE session_id = ?", ("worker-session-1",)
        )
        self.assertEqual(session["task_id"], self.task_id)
        log = self.core.paths.root / "worker-logs" / f"{attempt['id']}.jsonl"
        self.assertTrue(log.is_file())
        actual = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(Path(actual["cwd"]).resolve(), self.repo_path.resolve())
        self.assertEqual(Path(actual["pwd"]).resolve(), self.repo_path.resolve())
        self.assertIn("--standalone", actual["argv"])

    def test_provider_error_exit_zero_blocks_attempt(self) -> None:
        os.environ["FAKE_WORKER_MODE"] = "quota"
        receipt = self._dispatch()
        self.assertFalse(receipt["completed"])
        self.assertEqual(receipt["failure_kind"], "provider_quota")
        task = get_task(self.core.store, self.task_id)
        self.assertEqual(task["execution_status"], "blocked")
        attempt = self.core.store.one(
            "SELECT * FROM execution_attempts WHERE task_id = ?", (self.task_id,)
        )
        self.assertEqual(attempt["status"], "failed")

    def test_budget_blocks_before_attempt_and_spawn(self) -> None:
        update_task(
            self.core.store,
            self.task_id,
            metadata={"worker_budget_seconds": 0},
        )
        with self.assertRaises(BudgetExceeded):
            self._dispatch()
        self.assertEqual(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM execution_attempts WHERE task_id = ?",
                (self.task_id,),
            ),
            0,
        )
        self.assertFalse(self.receipt_path.exists())

    def test_trusted_host_acknowledgement_is_required(self) -> None:
        with self.assertRaises(ValidationError):
            worker.dispatch_task(
                self.core,
                self.runner,
                task_id=self.task_id,
                identity="alice",
                owner="alice",
                trusted_host=False,
                opencode_executable=str(self.executable),
            )
        self.assertEqual(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM execution_attempts WHERE task_id = ?",
                (self.task_id,),
            ),
            0,
        )

    def test_saved_session_is_bound_to_task_and_workspace(self) -> None:
        held = leases.acquire_work_leases(self.core.store, self.task_id, "alice", 300)
        task_lease = next(
            lease.ref for lease in held if lease.resource == f"task:{self.task_id}"
        )
        attempt_id = attempts.start_attempt(
            self.core.store,
            self.task_id,
            task_lease,
            plan_id=self.plan_id,
            subject_fingerprint=self.state.fingerprint,
        )
        try:
            worker.record_worker_session(
                self.core.store,
                session_id="other-session",
                task_id=self.task_id,
                attempt_id=attempt_id,
                workspace_path=str(self.base / "other-workspace"),
                model="opencode-go/deepseek-v4.1-flash",
            )
            with self.assertRaises(ValidationError):
                worker.assert_session_workspace(
                    self.core.store,
                    "other-session",
                    task_id=self.task_id,
                    workspace_path=str(self.repo_path),
                )
        finally:
            try:
                attempts.finish_attempt(
                    self.core.store,
                    attempt_id,
                    status="failed",
                    lease=task_lease,
                    notes="fixture cleanup",
                )
            except Exception:
                pass
            for lease in held:
                try:
                    leases.release(self.core.store, lease.ref)
                except Exception:
                    pass

    def test_lease_contention_blocks_dispatch(self) -> None:
        held = leases.acquire_work_leases(
            self.core.store, self.task_id, "other-owner", 300
        )
        try:
            with self.assertRaises(LeaseError):
                self._dispatch()
        finally:
            for lease in held:
                try:
                    leases.release(self.core.store, lease.ref)
                except Exception:
                    pass

    def test_worker_stop_confirms_identity_and_preserves_edits(self) -> None:
        held = leases.acquire_work_leases(self.core.store, self.task_id, "alice", 300)
        task_lease = next(
            lease.ref for lease in held if lease.resource == f"task:{self.task_id}"
        )
        attempt_id = attempts.start_attempt(
            self.core.store,
            self.task_id,
            task_lease,
            plan_id=self.plan_id,
            subject_fingerprint=self.state.fingerprint,
        )
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        try:
            worker._update_attempt_metadata(
                self.core.store,
                attempt_id,
                {
                    "worker_pid": process.pid,
                    "worker_pgid": process.pid,
                    "worker_process_identity": worker._process_identity(process.pid),
                },
            )
            user_file = self.repo_path / "user-edit.txt"
            user_file.write_text("preserve me", encoding="utf-8")

            def reap() -> None:
                time.sleep(0.2)
                try:
                    process.wait(timeout=5)
                except Exception:
                    pass

            reaper = threading.Thread(target=reap, daemon=True)
            reaper.start()
            stopped = worker.terminate_active_attempt(
                self.core.store, self.task_id, reason="test pause"
            )
            self.assertTrue(stopped["terminated"])
            reaper.join(timeout=5)
            process.wait(timeout=5)
            self.assertIsNotNone(process.poll())
            self.assertTrue(user_file.is_file())
            attempt = self.core.store.one(
                "SELECT * FROM execution_attempts WHERE id = ?", (attempt_id,)
            )
            self.assertEqual(attempt["status"], "interrupted")
            active = self.core.store.scalar(
                "SELECT COUNT(*) FROM resource_leases WHERE resource IN (?, ?) AND status = 'active'",
                (f"task:{self.task_id}", "heavy-worker"),
            )
            self.assertEqual(active, 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for lease in held:
                try:
                    leases.release(self.core.store, lease.ref)
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
