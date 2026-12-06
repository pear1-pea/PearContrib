from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from pearcontrib import leases, queue, worker, worktrees
from pearcontrib.errors import BudgetExceeded, ValidationError
from pearcontrib.service import Core
from pearcontrib.subprocess_runner import SubprocessRunner
from pearcontrib.tasks import create_task, get_task
from phase2_support import init_git_repo
from support import FakeClock, make_grant, make_plan, make_repository

FAKE_WORKER = r'''#!/usr/bin/env python3
import json, sys
sid = "containment-session"
print(json.dumps({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}}))
print(json.dumps({"type": "text", "sessionID": sid, "part": {"type": "text", "text": "done"}}))
'''


class WorkerContainmentTests(unittest.TestCase):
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
            title="Containment",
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
        state = worktrees.capture_owned_workspace(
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
                    state.fingerprint,
                    self.core.store.now_text(),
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

    def tearDown(self) -> None:
        try:
            leases.release_task_work_leases(self.core.store, self.task_id)
        except Exception:
            pass
        self.core.close()
        self.temporary.cleanup()

    def _tick(self):
        queue.enqueue_task(
            self.core.store, self.task_id, next_action="run the worker once"
        )
        return worker.tick_once(
            self.core,
            self.runner,
            identity="alice",
            owner="alice",
            mode="implement",
            trusted_host=True,
            timeout=5.0,
            opencode_executable=str(self.executable),
        )

    def _active_leases(self) -> int:
        return int(
            self.core.store.scalar(
                "SELECT COUNT(*) FROM resource_leases "
                "WHERE resource IN (?, ?) AND status = 'active'",
                (f"task:{self.task_id}", "heavy-worker"),
            )
        )

    def _assert_unconfirmed(self) -> None:
        self.assertEqual(self._active_leases(), 2)
        task = get_task(self.core.store, self.task_id)
        self.assertIn("containment", task["blocked_reason"])
        metadata = json.loads(task["metadata_json"])
        self.assertIn("worker_reconciliation_required", metadata)

    def _unconfirmed_adapter(self):
        original = worker.OpenCodeAdapter.run

        def wrapped(adapter, **kwargs):
            result = original(adapter, **kwargs)
            return replace(
                result,
                descendants_stopped=False,
                failure_kind="descendants_unconfirmed",
            )

        worker.OpenCodeAdapter.run = wrapped
        return original

    def test_post_capture_failure_preserves_unconfirmed_leases(self) -> None:
        original_adapter = self._unconfirmed_adapter()
        original_capture = worktrees.capture_owned_workspace
        calls = {"count": 0}

        def flaky_capture(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] >= 2:
                raise ValidationError("post-worker capture failed")
            return original_capture(*args, **kwargs)

        worktrees.capture_owned_workspace = flaky_capture
        try:
            with self.assertRaises(ValidationError):
                self._tick()
            self._assert_unconfirmed()
        finally:
            worktrees.capture_owned_workspace = original_capture
            worker.OpenCodeAdapter.run = original_adapter

    def test_session_persistence_failure_preserves_unconfirmed_leases(self) -> None:
        original_adapter = self._unconfirmed_adapter()
        original_record = worker.record_worker_session

        def fail_record(*args, **kwargs):
            raise ValidationError("session persistence failed")

        worker.record_worker_session = fail_record
        try:
            with self.assertRaises(ValidationError):
                self._tick()
            self._assert_unconfirmed()
        finally:
            worker.record_worker_session = original_record
            worker.OpenCodeAdapter.run = original_adapter

    def test_runner_exception_after_spawn_is_treated_as_unknown(self) -> None:
        original = worker.OpenCodeAdapter.run

        def crash_after_spawn(adapter, **kwargs):
            on_start = kwargs.get("on_start")
            if on_start is not None:
                on_start(SimpleNamespace(pid=os.getpid()))
            raise RuntimeError("runner crashed after spawn")

        worker.OpenCodeAdapter.run = crash_after_spawn
        try:
            with self.assertRaises(RuntimeError):
                self._tick()
            self._assert_unconfirmed()
        finally:
            worker.OpenCodeAdapter.run = original

    def test_pre_spawn_failure_releases_safe_leases(self) -> None:
        original = worker._budget_precheck

        def fail_budget(*args, **kwargs):
            raise BudgetExceeded("synthetic pre-spawn budget failure")

        worker._budget_precheck = fail_budget
        try:
            with self.assertRaises(BudgetExceeded):
                self._tick()
            self.assertEqual(self._active_leases(), 0)
            task = get_task(self.core.store, self.task_id)
            self.assertIn("queue dispatch failed", task["blocked_reason"])
        finally:
            worker._budget_precheck = original


if __name__ == "__main__":
    unittest.main()
