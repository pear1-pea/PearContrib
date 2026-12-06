from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pearcontrib import check_runner, leases, lifecycle, plans, reviews, worktrees
from pearcontrib.export import json_report, markdown_report
from pearcontrib.github import GhClient
from pearcontrib.publication import evaluate_publication_readiness
from pearcontrib.service import Core
from pearcontrib.tasks import update_task
from phase2_support import FakeGh, Phase2Runner, init_git_repo
from support import FakeClock, make_grant


class LifecycleIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.core = Core.open(self.base / "state", clock=self.clock, recover_on_open=False)
        self.fake = FakeGh()
        self.runner = Phase2Runner(self.fake)
        self.gh = GhClient(self.runner)
        self.repo_path = init_git_repo(self.base / "repo")

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _discover_and_task(self):
        discovered = lifecycle.discover_issue(
            self.core.store, self.gh, owner="acme", name="widget", number=1
        )
        lifecycle.triage_candidate(
            self.core.store,
            discovered["candidate_id"],
            verdict="ready",
            rationale="Reproducible and in scope",
        )
        task_id = lifecycle.create_task_from_candidate(
            self.core.store, discovered["candidate_id"], kind="feature"
        )
        task = self.core.store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        worktrees.register_worktree(
            self.core.store,
            task_id=task_id,
            repository_id=discovered["repository_id"],
            path=self.repo_path,
            owner="alice",
        )
        state = worktrees.capture_owned_workspace(
            self.core.store,
            self.runner,
            task_id=task_id,
            repository_id=discovered["repository_id"],
            path=self.repo_path,
            owner="alice",
        )
        return discovered, task_id, discovered["repository_id"], state

    def _ready(self):
        discovered, task_id, repo_id, state = self._discover_and_task()
        lifecycle.investigate_task(self.core.store, self.gh, task_id=task_id)
        plan_id = plans.create_plan(
            self.core.store,
            task_id=task_id,
            scope="Widget startup behavior only",
            criteria=[{"statement": "Startup behavior works", "check_kind": "acceptance"}],
        )
        plans.accept_plan(self.core.store, plan_id, accepted_by="maintainer")
        update_task(self.core.store, task_id, stage="planning")
        update_task(self.core.store, task_id, stage="implementing")
        make_grant(
            self.core,
            repo_id,
            task_id=task_id,
            plan_id=plan_id,
            identity="alice",
            actions=("local_execute", "create_pr"),
        )
        check_runner.add_check_definition(
            self.core.store,
            task_id=task_id,
            name="acceptance",
            kind="acceptance",
            command=["python3", "-c", "print('ok')"],
        )
        acquired = leases.acquire_work_leases(self.core.store, task_id, "alice", 300)
        try:
            check_runner.run_check(
                self.core.store,
                self.runner,
                self.core.artifacts,
                self.core.authorizer,
                task_id=task_id,
                name="acceptance",
                identity="alice",
                lease=next(
                    lease.ref for lease in acquired if lease.resource == f"task:{task_id}"
                ),
                worktree_path=self.repo_path,
                owner="alice",
            )
        finally:
            for lease in acquired:
                try:
                    leases.release(self.core.store, lease.ref)
                except Exception:
                    pass
        fingerprint = str(
            self.core.store.one(
                "SELECT fingerprint FROM workspaces WHERE task_id = ? ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            )["fingerprint"]
        )
        reviews.create_review(
            self.core.store,
            task_id=task_id,
            plan_id=plan_id,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=fingerprint,
        )
        update_task(self.core.store, task_id, stage="verifying", next_action="verify")
        return {
            "task_id": task_id,
            "repository_id": repo_id,
            "plan_id": plan_id,
            "fingerprint": fingerprint,
            "state": state,
        }

    def test_local_lifecycle_to_verified_draft_and_export(self) -> None:
        fixture = self._ready()
        task = self.core.store.one(
            "SELECT * FROM tasks WHERE id = ?", (fixture["task_id"],)
        )
        self.assertEqual(task["stage"], "verifying")
        result = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=fixture["task_id"],
            identity="alice",
        )
        self.assertTrue(result.ready, result.blockers)
        report = json.loads(json_report(self.core.store, fixture["task_id"]))
        self.assertEqual(report["task"]["id"], fixture["task_id"])
        self.assertTrue(report["unknowns"] or report["limits"])
        markdown = markdown_report(self.core.store, fixture["task_id"])
        self.assertIn("## Unknowns and limits", markdown)
        self.assertIn("acceptance", markdown)

    def test_pause_and_resume_preserve_user_edits(self) -> None:
        fixture = self._ready()
        user_file = self.repo_path / "manual-note.txt"
        user_file.write_text("do not touch", encoding="utf-8")
        lifecycle.pause_task(self.core.store, fixture["task_id"], reason="waiting")
        self.assertTrue(user_file.exists())
        lifecycle.resume_task(self.core.store, fixture["task_id"])
        self.assertTrue(user_file.exists())
        self.assertEqual(user_file.read_text(encoding="utf-8"), "do not touch")
        task = self.core.store.one(
            "SELECT * FROM tasks WHERE id = ?", (fixture["task_id"],)
        )
        self.assertEqual(task["execution_status"], "queued")
        lifecycle.cancel_task(
            self.core.store, fixture["task_id"], reason="user withdrew"
        )
        self.assertTrue(user_file.exists())
        self.assertEqual(
            self.core.store.one(
                "SELECT outcome FROM tasks WHERE id = ?", (fixture["task_id"],)
            )["outcome"],
            "withdrawn",
        )

    def test_stale_dedup_and_policy_block_publication(self) -> None:
        fixture = self._ready()
        self.clock.advance(25 * 60 * 60)
        result = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=fixture["task_id"],
            identity="alice",
        )
        self.assertFalse(result.ready)
        self.assertIn("stale_or_missing_dedup_observation", result.blockers)
        self.assertIn("stale_or_missing_policy_observation", result.blockers)

    def test_partial_pagination_is_not_treated_complete(self) -> None:
        discovered, task_id, repo_id, state = self._discover_and_task()
        partial = GhClient(
            self.runner,
            max_pages=1,
            per_page=100,
        )
        self.fake.pr_search_results = [
            {
                "number": 100 + index,
                "title": f"Similar widget PR {index}",
                "state": "open",
                "url": f"https://example.invalid/pr/{index}",
            }
            for index in range(200)
        ]
        info = lifecycle.investigate_task(
            self.core.store, partial, task_id=task_id
        )
        self.assertFalse(info["dedup_complete"])
        snapshot = self.core.store.one(
            "SELECT * FROM remote_snapshots WHERE task_id = ? AND kind = 'dedup' ORDER BY rowid DESC",
            (task_id,),
        )
        self.assertEqual(snapshot["complete"], 0)
        evidence = self.core.store.one(
            "SELECT metadata_json FROM evidence WHERE task_id = ? AND category = 'dedup' ORDER BY rowid DESC",
            (task_id,),
        )
        metadata = json.loads(evidence["metadata_json"])
        self.assertFalse(metadata["complete"])
        self.assertEqual(metadata["outcome"], "incomplete")

    def test_overlap_requires_disposition(self) -> None:
        fixture = self._ready()
        self.fake.pr_search_results = [
            {
                "number": 88,
                "title": "Similar widget fix",
                "state": "open",
                "url": "https://example.invalid/pr/88",
            }
        ]
        lifecycle.investigate_task(
            self.core.store, self.gh, task_id=fixture["task_id"]
        )
        result = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=fixture["task_id"],
            identity="alice",
        )
        self.assertIn("overlap_disposition_required", result.blockers)
        lifecycle.record_overlap(
            self.core.store,
            task_id=fixture["task_id"],
            disposition="continue_with_reason",
            reason="Our change covers a distinct code path",
        )
        result = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=fixture["task_id"],
            identity="alice",
        )
        self.assertTrue(result.ready, result.blockers)
        lifecycle.investigate_task(
            self.core.store, self.gh, task_id=fixture["task_id"]
        )
        result = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=fixture["task_id"],
            identity="alice",
        )
        self.assertIn("overlap_disposition_required", result.blockers)

    def test_resume_refreshes_observations_without_rerunning_checks(self) -> None:
        fixture = self._ready()
        checks_before = self.core.store.scalar(
            "SELECT COUNT(*) FROM checks WHERE task_id = ?", (fixture["task_id"],)
        )
        lifecycle.pause_task(self.core.store, fixture["task_id"])
        self.clock.advance(25 * 60 * 60)
        lifecycle.investigate_task(
            self.core.store, self.gh, task_id=fixture["task_id"]
        )
        lifecycle.resume_task(self.core.store, fixture["task_id"])
        checks_after = self.core.store.scalar(
            "SELECT COUNT(*) FROM checks WHERE task_id = ?", (fixture["task_id"],)
        )
        self.assertEqual(checks_before, checks_after)
        result = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=fixture["task_id"],
            identity="alice",
        )
        self.assertTrue(result.ready, result.blockers)


if __name__ == "__main__":
    unittest.main()
