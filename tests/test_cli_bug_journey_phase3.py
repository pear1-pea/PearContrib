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
from phase2_support import FakeGh, Phase2Runner, init_git_repo, run_git


FAKE_BUG_WORKER = r'''#!/usr/bin/env python3
import json, pathlib
sid = "bug-journey-session"
print(json.dumps({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}}))
code = pathlib.Path("code.py")
if code.is_file() and "FIXED" not in code.read_text(encoding="utf-8"):
    code.write_text("FIXED\n", encoding="utf-8")
print(json.dumps({"type": "text", "sessionID": sid, "part": {"type": "text", "text": "done"}}))
'''

REGRESSION_TEST = (
    "import pathlib, sys\n"
    "sys.exit(0 if pathlib.Path('code.py').read_text().strip() == 'FIXED' else 1)\n"
)


class CliBugJourneyTests(unittest.TestCase):

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.state = self.base / "state"
        self.repo_path = init_git_repo(self.base / "repo")
        (self.repo_path / "code.py").write_text("BROKEN\n", encoding="utf-8")
        (self.repo_path / "test_regression.py").write_text(
            REGRESSION_TEST, encoding="utf-8"
        )
        run_git(self.repo_path, "add", ".")
        run_git(self.repo_path, "commit", "-m", "broken fixture")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        fake = self.bin / "opencode"
        fake.write_text(FAKE_BUG_WORKER, encoding="utf-8")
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
            code = cli.main(["--json", "--state-dir", str(self.state), *args])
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

    def _prepare_bug_task(self):
        self._ok(
            "repo",
            "add",
            "--owner",
            "acme",
            "--name",
            "widget",
            "--github-id",
            "1001",
            "--default-branch",
            "main",
        )
        discovered = self._ok(
            "discover",
            "--repo",
            "acme/widget",
            "--issue",
            "1",
            "--create-task",
            "--kind",
            "bug",
        )
        task_id = discovered["task_id"]
        self._ok(
            "workspace",
            "record",
            task_id,
            "--path",
            str(self.repo_path),
            "--owner",
            "alice",
        )
        self._ok("investigate", task_id)
        plan = self._ok(
            "plan",
            "create",
            task_id,
            "--scope",
            "Widget bug fix",
            "--criterion",
            "Bug is fixed|fixed",
        )
        self._ok("plan", "accept", plan["plan_id"], "--by", "maintainer")
        repository_id = self._ok("repo", "list")["repositories"][0]["id"]
        self._ok(
            "grants",
            "create",
            "--identity",
            "alice",
            "--repository-id",
            repository_id,
            "--task",
            task_id,
            "--plan",
            plan["plan_id"],
            "--actions",
            "local_execute",
            "commit",
            "create_pr",
        )
        self._ok("task", "advance", task_id, "--stage", "implementing")
        return task_id

    def test_cli_bug_journey_to_merged_archive(self) -> None:
        task_id = self._prepare_bug_task()
        self._ok(
            "check",
            "add",
            task_id,
            "--name",
            "baseline",
            "--kind",
            "baseline",
            "--command",
            "python3 test_regression.py",
            "--expected",
            "fail",
        )
        baseline = self._ok(
            "check",
            "run",
            task_id,
            "--name",
            "baseline",
            "--identity",
            "alice",
            "--owner",
            "alice",
        )
        self.assertEqual(baseline["status"], "failed")
        worker = self._ok(
            "worker",
            "run",
            task_id,
            "--identity",
            "alice",
            "--owner",
            "alice",
            "--trusted-host",
        )
        self.assertTrue(worker["completed"])
        self.assertEqual(worker["session_id"], "bug-journey-session")
        self.assertTrue(worker["changed_during_worker"])
        self.assertEqual(
            (self.repo_path / "code.py").read_text(encoding="utf-8").strip(), "FIXED"
        )
        self.assertEqual(
            self._ok("status", task_id)["checks"][0]["kind"], "baseline"
        )
        committed = self._ok(
            "commit",
            task_id,
            "--identity",
            "alice",
            "--owner",
            "alice",
            "--message",
            "Fix widget regression",
            "--path",
            "code.py",
        )
        self.assertEqual(len(committed["commit"]), 40)
        self._ok(
            "check",
            "add",
            task_id,
            "--name",
            "fixed",
            "--kind",
            "fixed",
            "--command",
            "python3 test_regression.py",
            "--expected",
            "pass",
        )
        fixed = self._ok(
            "check",
            "run",
            task_id,
            "--name",
            "fixed",
            "--identity",
            "alice",
            "--owner",
            "alice",
        )
        self.assertEqual(fixed["status"], "passed")
        self._ok(
            "check",
            "classify",
            baseline["check_id"],
            "--classification",
            "target_failure",
            "--rationale",
            "the regression test failed on the unfixed source",
        )
        paired = self._ok(
            "check",
            "pair",
            task_id,
            "--baseline",
            baseline["check_id"],
            "--result",
            fixed["check_id"],
            "--by",
            "alice",
            "--kind",
            "bug",
            "--rationale",
            "same test command and cwd before and after the tracked fix",
        )
        self.assertEqual(paired["kind"], "bug")
        self.assertEqual(
            len(self._ok("check", "pairs", task_id)["pairings"]), 1
        )
        self._ok("investigate", task_id)
        self._ok("task", "advance", task_id, "--stage", "verifying")
        self._ok(
            "review",
            "record",
            task_id,
            "--decision",
            "approved",
            "--reviewer",
            "maintainer",
        )
        verified = self._ok("verify", task_id, "--identity", "alice")
        self.assertTrue(verified["ready"], verified["blockers"])
        preview = self._ok(
            "deliver",
            task_id,
            "--identity",
            "alice",
            "--owner",
            "alice",
            "--branch",
            "main",
            "--base",
            "main",
            "--title",
            "Fix widget regression",
            "--body",
            "Fixes widget regression",
            "--no-push",
            "--dry-run",
        )
        self.assertTrue(preview["ready"], preview["blockers"])
        published = self._ok(
            "deliver",
            task_id,
            "--identity",
            "alice",
            "--owner",
            "alice",
            "--branch",
            "main",
            "--base",
            "main",
            "--title",
            "Fix widget regression",
            "--body",
            "Fixes widget regression",
            "--no-push",
            "--draft",
        )
        self.assertEqual(published["pull_request"]["number"], 7)
        self.assertTrue(self.fake.prs[0]["isDraft"])
        self.fake.pr_reviews = [
            {
                "id": 1,
                "state": "CHANGES_REQUESTED",
                "body": "Please adjust",
                "user": {"login": "reviewer"},
            }
        ]
        self.fake.pr_review_comments = [
            {
                "id": 2,
                "body": "please adjust this branch",
                "path": "code.py",
                "line": 1,
                "commit_id": "e" * 40,
            }
        ]
        synced = self._ok("sync", task_id, "--owner", "cli:local")
        self.assertTrue(synced["review_blocked"])
        self.assertEqual(len(synced["review_items"]), 1)
        self._ok("pause", task_id, "--reason", "user paused")
        self.assertEqual(
            self._ok("status", task_id)["task"]["execution_status"], "paused"
        )
        self._ok("resume", task_id)
        resumed = self._ok(
            "worker",
            "resume",
            task_id,
            "--identity",
            "alice",
            "--owner",
            "alice",
            "--session",
            "bug-journey-session",
            "--mode",
            "investigate",
            "--trusted-host",
        )
        self.assertTrue(resumed["completed"])
        self.assertEqual(resumed["session_id"], "bug-journey-session")
        self.fake.prs[0]["state"] = "closed"
        self.fake.prs[0]["mergedAt"] = "2026-01-01T00:00:00Z"
        merged = self._ok("sync", task_id, "--owner", "cli:local")
        self.assertTrue(merged["merged"])
        task = self._ok("status", task_id)["task"]
        self.assertEqual(task["stage"], "archived")
        self.assertEqual(task["outcome"], "merged")

    def test_cli_bootstrap_failure_cannot_be_classified_as_reproduction(self) -> None:
        task_id = self._prepare_bug_task()
        self._ok(
            "check",
            "add",
            task_id,
            "--name",
            "bootstrap-baseline",
            "--kind",
            "baseline",
            "--command",
            "definitely-not-a-real-executable",
            "--expected",
            "fail",
        )
        baseline = self._ok(
            "check",
            "run",
            task_id,
            "--name",
            "bootstrap-baseline",
            "--identity",
            "alice",
            "--owner",
            "alice",
        )
        self.assertEqual(baseline["status"], "failed")
        code, data, err = self._run(
            "check",
            "classify",
            baseline["check_id"],
            "--classification",
            "target_failure",
            "--rationale",
            "not a reproduction",
        )
        self.assertEqual(code, 2, err)
        self.assertFalse(data["ok"])
        self.assertIn("environment", data["error"])

if __name__ == "__main__":
    unittest.main()
