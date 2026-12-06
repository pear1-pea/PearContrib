from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from types import SimpleNamespace
from pearcontrib.repositories import create_repository
from pearcontrib.service import Core
from pearcontrib.tasks import create_task
from pearcontrib.github import GhClient
from pearcontrib import cli_actions
from pearcontrib.subprocess_runner import DEFAULT_ENV_KEYS
from phase2_support import FakeGh, Phase2Runner, init_git_repo


class CLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.state = Path(self.temporary.name) / "state"
        self.env = dict(os.environ)
        project_root = str(Path(__file__).resolve().parents[1])
        self.env.setdefault("PYTHONPATH", project_root + "/src")
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _cli(self, *args: str):
        return subprocess.run(
            [sys.executable, "-m", "pearcontrib", *args],
            cwd=Path(__file__).resolve().parents[1],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_help_and_version(self) -> None:
        help_result = self._cli("--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("deliver", help_result.stdout)
        self.assertIn("discover", help_result.stdout)
        version = self._cli("--json", "version")
        self.assertEqual(version.returncode, 0)
        self.assertEqual(json.loads(version.stdout)["version"], "0.1.0")
        trailing = self._cli("version", "--json")
        self.assertEqual(trailing.returncode, 0)
        self.assertEqual(json.loads(trailing.stdout)["version"], "0.1.0")

    def test_json_failure_and_doctor_are_well_formed(self) -> None:
        failure = self._cli("--json", "--state-dir", str(self.state), "status", "task_missing")
        self.assertEqual(failure.returncode, 2)
        payload = json.loads(failure.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("not found", payload["error"])
        self.assertNotIn("Traceback", failure.stderr)
        doctor = self._cli("--json", "--state-dir", str(self.state), "doctor")
        self.assertEqual(doctor.returncode, 0)
        report = json.loads(doctor.stdout)
        self.assertTrue(report["ok"])
        self.assertIn("github", report)

    def test_repo_task_and_export(self) -> None:
        repo = self._cli(
            "--json", "--state-dir", str(self.state), "repo", "add",
            "--owner", "acme", "--name", "widget", "--github-id", "1001",
        )
        self.assertEqual(repo.returncode, 0, repo.stderr)
        repository_id = json.loads(repo.stdout)["repository_id"]
        task = self._cli(
            "--json", "--state-dir", str(self.state), "task", "create",
            "--repository-id", repository_id, "--kind", "docs",
            "--title", "Document the widget",
        )
        self.assertEqual(task.returncode, 0, task.stderr)
        task_id = json.loads(task.stdout)["task_id"]
        exported = self._cli(
            "--json", "--state-dir", str(self.state), "export", task_id,
            "--format", "json",
        )
        self.assertEqual(exported.returncode, 0, exported.stderr)
        report = json.loads(exported.stdout)
        self.assertEqual(report["task"]["id"], task_id)
        self.assertIn("limits", report)
        markdown = self._cli(
            "--json", "--state-dir", str(self.state), "export", task_id,
            "--format", "markdown",
        )
        self.assertEqual(markdown.returncode, 0)
        self.assertIn("## Unknowns and limits", markdown.stdout)

    def test_export_redacts_common_secrets(self) -> None:
        with Core.open(self.state, recover_on_open=False) as core:
            repo = create_repository(
                core.store, owner="acme", name="widget", github_id="1001"
            )
            task = create_task(
                core.store,
                repository_id=repo,
                kind="docs",
                title="Token ghp_abcdefghijklmnopqrstuvwxyz123456",
                stage="triaged",
                next_action="investigate",
            )
        exported = self._cli(
            "--json", "--state-dir", str(self.state), "export", task, "--format", "json"
        )
        self.assertEqual(exported.returncode, 0)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz123456", exported.stdout)
        self.assertIn("REDACTED", exported.stdout)

    def test_discover_handler_uses_gh_adapter_and_explicit_triage(self) -> None:
        fake = FakeGh()
        gh = GhClient(Phase2Runner(fake))
        with Core.open(self.state, recover_on_open=False) as core:
            result = cli_actions.discover(
                core,
                SimpleNamespace(
                    repo="acme/widget", issue=1, create_task=True, kind="bug"
                ),
                gh=gh,
            )
            self.assertTrue(result["task_id"].startswith("task_"))
            candidate = core.store.one(
                "SELECT * FROM candidates WHERE id = ?", (result["candidate_id"],)
            )
            self.assertEqual(candidate["status"], "ready")
            task = core.store.one(
                "SELECT * FROM tasks WHERE id = ?", (result["task_id"],)
            )
            self.assertEqual(task["kind"], "bug")
            self.assertEqual(task["stage"], "triaged")

    def test_deliver_dry_run_is_read_only(self) -> None:
        from pearcontrib import evidence, plans, reviews, worktrees
        from support import make_grant

        repo_path = init_git_repo(Path(self.temporary.name) / "repo")
        runner = Phase2Runner(fake_gh=object())
        with Core.open(self.state, recover_on_open=False) as core:
            repository_id = create_repository(
                core.store, owner="acme", name="widget", github_id="1001"
            )
            task_id = create_task(
                core.store,
                repository_id=repository_id,
                kind="feature",
                title="Fix widget",
                stage="verifying",
                next_action="publish",
            )
            plan_id = plans.create_plan(
                core.store,
                task_id=task_id,
                scope="Widget fix",
                criteria=[{"statement": "Works", "check_kind": "acceptance"}],
            )
            plans.accept_plan(core.store, plan_id, accepted_by="maintainer")
            worktrees.register_worktree(
                core.store,
                task_id=task_id,
                repository_id=repository_id,
                path=repo_path,
                owner="alice",
            )
            state = worktrees.capture_owned_workspace(
                core.store,
                runner,
                task_id=task_id,
                repository_id=repository_id,
                path=repo_path,
                owner="alice",
                environment={
                    key: self.env[key]
                    for key in DEFAULT_ENV_KEYS
                    if key in self.env
                },
            )
            evidence.record_check(
                core.store,
                task_id=task_id,
                plan_id=plan_id,
                name="acceptance",
                kind="acceptance",
                status="passed",
                commands=["true"],
                exit_code=0,
                log_artifact_id=core.artifacts.put_bytes(b"log"),
                subject_fingerprint=state.fingerprint,
            )
            for category in ("dedup", "policy"):
                evidence.record_observation(
                    core.store,
                    task_id=task_id,
                    category=category,
                    statement="complete",
                    source="gh",
                    subject_fingerprint=state.fingerprint,
                    metadata={"complete": True, "outcome": "complete"},
                )
            reviews.create_review(
                core.store,
                task_id=task_id,
                plan_id=plan_id,
                reviewer="maintainer",
                decision="approved",
                subject_fingerprint=state.fingerprint,
            )
            make_grant(
                core,
                repository_id,
                task_id=task_id,
                plan_id=plan_id,
                identity="alice",
                actions=("create_pr",),
            )
            before = core.store.scalar("SELECT COUNT(*) FROM operations")
        result = self._cli(
            "--json", "--state-dir", str(self.state), "deliver", task_id,
            "--identity", "alice", "--owner", "alice", "--branch", "main",
            "--base", "main", "--title", "Fix widget", "--body", "Fixes it",
            "--no-push", "--dry-run",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertTrue(payload["ready"], payload["blockers"])
        with Core.open(self.state, recover_on_open=False) as core:
            after = core.store.scalar("SELECT COUNT(*) FROM operations")
            self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
