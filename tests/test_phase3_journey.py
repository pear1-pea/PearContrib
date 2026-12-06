from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from pearcontrib import cli
from phase2_support import FakeGh, Phase2Runner, init_git_repo

FAKE_OPENCODE = r'''#!/usr/bin/env python3
import json, sys
print(json.dumps({"type": "step_start", "sessionID": "journey-session", "part": {"type": "step-start"}}))
print(json.dumps({"type": "text", "sessionID": "journey-session", "part": {"type": "text", "text": "implementation complete"}}))
'''


class Phase3JourneyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.state = self.base / "state"
        self.repo_path = init_git_repo(self.base / "repo")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        fake = self.bin / "opencode"
        fake.write_text(FAKE_OPENCODE, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(self.bin) + os.pathsep + self.old_path
        self.fake = FakeGh()
        self.original_runner = cli.SubprocessRunner
        cli.SubprocessRunner = lambda: Phase2Runner(self.fake)

    def tearDown(self) -> None:
        cli.SubprocessRunner = self.original_runner
        os.environ["PATH"] = self.old_path
        self.temporary.cleanup()

    def _run(self, *args):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                ["--json", "--state-dir", str(self.state), *args]
            )
        text = out.getvalue().strip()
        data = None
        if text:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                data = text
        return code, data, err.getvalue()

    def _ok(self, *args):
        code, data, err = self._run(*args)
        self.assertEqual(code, 0, f"{args}: {err}\n{data}")
        return data

    def test_offline_cli_journey_to_merged_archive(self) -> None:
        self._ok(
            "repo", "add", "--owner", "acme", "--name", "widget",
            "--github-id", "1001", "--default-branch", "main",
        )
        discovered = self._ok(
            "discover", "--repo", "acme/widget", "--issue", "1",
            "--create-task", "--kind", "feature",
        )
        task_id = discovered["task_id"]
        self._ok(
            "workspace", "record", task_id, "--path", str(self.repo_path),
            "--owner", "alice",
        )
        self._ok("investigate", task_id)
        plan = self._ok(
            "plan", "create", task_id, "--scope", "Widget behavior",
            "--criterion", "Behavior works|acceptance",
        )
        self._ok("plan", "accept", plan["plan_id"], "--by", "maintainer")
        repository_id = self._ok("repo", "list")["repositories"][0]["id"]
        self._ok(
            "grants", "create", "--identity", "alice",
            "--repository-id", repository_id, "--task", task_id,
            "--plan", plan["plan_id"], "--actions", "local_execute", "create_pr",
        )
        self._ok("task", "advance", task_id, "--stage", "implementing")
        worker = self._ok(
            "worker", "run", task_id, "--identity", "alice", "--owner", "alice",
            "--trusted-host",
        )
        self.assertTrue(worker["completed"])
        self.assertEqual(worker["session_id"], "journey-session")

        self._ok("task", "advance", task_id, "--stage", "verifying")
        self._ok(
            "check", "add", task_id, "--name", "acceptance",
            "--kind", "acceptance", "--command", "python3 -c pass",
        )
        self._ok(
            "check", "run", task_id, "--name", "acceptance",
            "--identity", "alice", "--owner", "alice",
        )
        self._ok(
            "review", "record", task_id, "--decision", "approved",
            "--reviewer", "maintainer",
        )
        verified = self._ok("verify", task_id, "--identity", "alice")
        self.assertTrue(verified["ready"], verified["blockers"])
        preview = self._ok(
            "deliver", task_id, "--identity", "alice", "--owner", "alice",
            "--branch", "main", "--base", "main", "--title", "Fix widget",
            "--body", "Fixes widget", "--no-push", "--dry-run",
        )
        self.assertTrue(preview["ready"], preview["blockers"])
        published = self._ok(
            "deliver", task_id, "--identity", "alice", "--owner", "alice",
            "--branch", "main", "--base", "main", "--title", "Fix widget",
            "--body", "Fixes widget", "--no-push",
        )
        self.assertEqual(published["pull_request"]["number"], 7)
        task = self._ok("status", task_id)["task"]
        self.assertEqual(task["stage"], "follow_up")

        self.fake.prs[0]["state"] = "closed"
        self.fake.prs[0]["mergedAt"] = "2026-01-01T00:00:00Z"
        synced = self._ok("sync", task_id, "--owner", "cli:local")
        self.assertTrue(synced["merged"])
        task = self._ok("status", task_id)["task"]
        self.assertEqual(task["stage"], "archived")
        self.assertEqual(task["outcome"], "merged")


if __name__ == "__main__":
    unittest.main()
