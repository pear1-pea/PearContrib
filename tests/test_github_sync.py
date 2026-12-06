from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import leases, pull_requests, reviews, sync
from pearcontrib.errors import ConflictError
from pearcontrib.github import GhClient, GithubError
from pearcontrib.service import Core
from phase2_support import FakeGh, Phase2Runner
from support import FakeClock, make_plan, make_repository, make_task, make_workspace


class GitHubPaginationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeGh()
        self.runner = Phase2Runner(self.fake)

    def test_issue_thread_paginates_comments_and_timeline(self) -> None:
        self.fake.issue_comments = [
            {"id": index, "body": f"comment {index}"} for index in range(150)
        ]
        self.fake.timeline = [
            {"event": "commented", "id": index} for index in range(120)
        ]
        gh = GhClient(self.runner)
        thread = gh.issue_thread("acme", "widget", 1)
        self.assertTrue(thread["complete"])
        self.assertEqual(len(thread["comments"]), 150)
        self.assertEqual(len(thread["timeline"]), 120)
        self.assertEqual(thread["comments_page"]["page_count"], 2)

    def test_pagination_limit_is_explicitly_incomplete(self) -> None:
        self.fake.issue_comments = [
            {"id": index, "body": f"comment {index}"} for index in range(500)
        ]
        gh = GhClient(self.runner, max_pages=2)
        thread = gh.issue_thread("acme", "widget", 1)
        self.assertFalse(thread["complete"])
        self.assertTrue(thread["comments_page"]["truncated"])
        self.assertIn("pagination limit", thread["unknown_reason"])

    def test_missing_policy_files_are_absent_not_unknown(self) -> None:
        gh = GhClient(self.runner)
        policy = gh.repo_policy("acme", "widget", "main")
        files = {item["path"]: item for item in policy["files"]}
        self.assertTrue(files["CONTRIBUTING.md"]["found"])
        self.assertFalse(files["CODE_OF_CONDUCT.md"]["found"])
        self.assertNotIn("unknown", files["CODE_OF_CONDUCT.md"])

    def test_search_results_expose_truncation(self) -> None:
        self.fake.pr_search_results = [
            {"number": index, "title": f"PR {index}", "state": "open"}
            for index in range(200)
        ]
        gh = GhClient(self.runner, max_pages=1)
        result = gh.search_pull_requests("acme", "widget", "widget")
        self.assertFalse(result["complete"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["item_count"], 100)

    def test_empty_search_wrapper_is_complete_and_not_an_error(self) -> None:
        gh = GhClient(self.runner)
        result = gh.search_pull_requests("acme", "widget", "nothing")
        self.assertEqual(result["results"], [])
        self.assertTrue(result["complete"])
        self.assertFalse(result["truncated"])
        self.assertEqual(result["total_count"], 0)
        self.assertFalse(result["incomplete_results"])
        self.assertEqual(result["result_cap"], 1000)

    def test_empty_check_runs_wrapper_is_complete_and_not_an_error(self) -> None:
        gh = GhClient(self.runner)
        page = gh.check_runs("acme", "widget", "a" * 40)
        self.assertEqual(page.items, [])
        self.assertTrue(page.complete)
        self.assertFalse(page.truncated)
        self.assertEqual(page.total_count, 0)
        self.assertIsNone(page.unknown_reason)

    def test_check_runs_paginates_real_envelope(self) -> None:
        self.fake.check_runs = [
            {"id": index, "name": f"check {index}", "status": "completed",
             "conclusion": "success"}
            for index in range(150)
        ]
        gh = GhClient(self.runner)
        page = gh.check_runs("acme", "widget", "a" * 40)
        self.assertTrue(page.complete)
        self.assertEqual(page.item_count, 150)
        self.assertEqual(page.page_count, 2)
        self.assertEqual(page.total_count, 150)

    def test_check_runs_limit_is_explicitly_incomplete(self) -> None:
        self.fake.check_runs = [
            {"id": index, "name": f"check {index}", "status": "completed",
             "conclusion": "success"}
            for index in range(150)
        ]
        gh = GhClient(self.runner, max_pages=1)
        page = gh.check_runs("acme", "widget", "a" * 40)
        self.assertFalse(page.complete)
        self.assertTrue(page.truncated)
        self.assertEqual(page.item_count, 100)
        self.assertIn("pagination limit", page.unknown_reason)

    def test_search_paginates_real_envelope(self) -> None:
        self.fake.pr_search_results = [
            {"number": index, "title": f"PR {index}", "state": "open"}
            for index in range(150)
        ]
        gh = GhClient(self.runner)
        result = gh.search_pull_requests("acme", "widget", "widget")
        self.assertTrue(result["complete"])
        self.assertEqual(result["item_count"], 150)
        self.assertEqual(result["page_count"], 2)
        self.assertEqual(result["total_count"], 150)

    def test_search_incomplete_flag_short_page_is_not_complete(self) -> None:
        self.fake.pr_search_results = [
            {"number": index, "title": f"PR {index}", "state": "open"}
            for index in range(3)
        ]
        self.fake.search_incomplete_results = True
        gh = GhClient(self.runner)
        result = gh.search_pull_requests("acme", "widget", "widget")
        self.assertFalse(result["complete"])
        self.assertTrue(result["truncated"])
        self.assertTrue(result["incomplete_results"])
        self.assertIn("incomplete", result["unknown_reason"])

    def test_search_honors_github_1000_result_cap(self) -> None:
        self.fake.pr_search_results = [
            {"number": index, "title": f"PR {index}", "state": "open"}
            for index in range(1200)
        ]
        gh = GhClient(self.runner, max_pages=20)
        result = gh.search_pull_requests("acme", "widget", "widget")
        self.assertFalse(result["complete"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["item_count"], 1000)
        self.assertEqual(result["page_count"], 10)
        self.assertEqual(result["result_cap"], 1000)
        self.assertIn("1000-result cap", result["unknown_reason"])

    def test_malformed_search_envelope_fails_actionably(self) -> None:
        self.fake.search_envelope = {"total_count": 0, "incomplete_results": False}
        gh = GhClient(self.runner)
        with self.assertRaisesRegex(GithubError, "missing 'items'"):
            gh.search_pull_requests("acme", "widget", "widget")

    def test_malformed_check_runs_envelope_fails_actionably(self) -> None:
        self.fake.check_runs_envelope = {"total_count": 0}
        gh = GhClient(self.runner)
        with self.assertRaisesRegex(GithubError, "missing 'check_runs'"):
            gh.check_runs("acme", "widget", "a" * 40)


class CISyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.core = Core.open(
            Path(self.temporary.name) / "state", clock=self.clock, recover_on_open=False
        )
        self.fake = FakeGh()
        self.runner = Phase2Runner(self.fake)
        self.gh = GhClient(self.runner)
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(
            self.core, self.repository_id, stage="verifying", next_action="watch PR"
        )
        self.plan_id = make_plan(self.core, self.task_id)
        self.fingerprint = make_workspace(self.core, self.task_id).fingerprint
        self.pr_id = pull_requests.record_pull_request(
            self.core.store,
            task_id=self.task_id,
            number=7,
            url="https://example.invalid/acme/widget/pull/7",
            state="open",
            head_sha="a" * 40,
            base_branch="main",
        )
        self.fake.prs = [
            {
                "number": 7,
                "url": "https://example.invalid/acme/widget/pull/7",
                "title": "Widget fix",
                "state": "open",
                "body": "body",
                "headRefName": "feature",
                "headRefOid": "a" * 40,
                "baseRefName": "main",
            }
        ]

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_missing_and_queued_ci_is_not_green(self) -> None:
        self.fake.check_runs = []
        self.fake.statuses = []
        result = sync.sync_task(
            self.core.store, self.gh, task_id=self.task_id, monitor_owner="cli:test"
        )
        self.assertEqual(result["ci"]["state"], "absent")
        self.assertFalse(result["ci"]["green"])
        self.assertFalse(result["ci"]["known"])
        self.fake.check_runs = [
            {"id": 1, "name": "tests", "status": "queued", "conclusion": None}
        ]
        result = sync.sync_task(
            self.core.store, self.gh, task_id=self.task_id, monitor_owner="cli:test"
        )
        self.assertEqual(result["ci"]["state"], "queued")
        self.assertFalse(result["ci"]["green"])

    def test_ci_terminal_states_are_distinguished(self) -> None:
        base = {
            "check_runs": [],
            "statuses": [],
            "complete": True,
            "unknown_reason": None,
        }
        self.assertEqual(
            sync.aggregate_ci(
                {**base, "check_runs": [{"status": "completed", "conclusion": "failure"}]}
            )["state"],
            "failing",
        )
        self.assertEqual(
            sync.aggregate_ci(
                {**base, "check_runs": [{"status": "completed", "conclusion": "cancelled"}]}
            )["state"],
            "cancelled",
        )
        self.assertEqual(
            sync.aggregate_ci(
                {**base, "check_runs": [{"status": "completed", "conclusion": "blocked"}]}
            )["state"],
            "blocked",
        )
        self.assertEqual(
            sync.aggregate_ci(
                {**base, "check_runs": [{"status": "completed", "conclusion": "mystery"}]}
            )["state"],
            "unknown",
        )

    def test_new_head_invalidates_checks_and_reviews(self) -> None:
        from pearcontrib import evidence

        check_id = evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            name="acceptance",
            kind="acceptance",
            status="passed",
            commands=["true"],
            exit_code=0,
            log_artifact_id=self.core.artifacts.put_bytes(b"log"),
            subject_fingerprint=self.fingerprint,
        )
        review_id = reviews.create_review(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=self.fingerprint,
        )
        self.fake.prs[0]["headRefOid"] = "b" * 40
        result = sync.sync_task(
            self.core.store, self.gh, task_id=self.task_id, monitor_owner="cli:test"
        )
        self.assertTrue(result["head_changed"])
        self.assertEqual(
            self.core.store.one("SELECT status FROM checks WHERE id = ?", (check_id,))["status"],
            "stale",
        )
        self.assertEqual(
            self.core.store.one("SELECT status FROM reviews WHERE id = ?", (review_id,))["status"],
            "stale",
        )

    def test_review_items_and_monitor_ownership(self) -> None:
        self.fake.pr_review_comments = [
            {
                "id": 501,
                "body": "Please handle the None case",
                "path": "code.py",
                "line": 10,
                "commit_id": "a" * 40,
            }
        ]
        self.fake.requested_reviewers = [{"login": "maintainer"}]
        result = sync.sync_task(
            self.core.store, self.gh, task_id=self.task_id, monitor_owner="cli:test"
        )
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["review_items"][0]["state"], "open")
        sync.mark_review_item(
            self.core.store, result["review_items"][0]["id"], state="code_addressed"
        )
        self.assertEqual(
            self.core.store.one(
                "SELECT state FROM review_items WHERE id = ?",
                (result["review_items"][0]["id"],),
            )["state"],
            "code_addressed",
        )
        with self.assertRaises(ConflictError):
            sync.sync_task(
                self.core.store, self.gh, task_id=self.task_id, monitor_owner="other"
            )
        snapshots_before = self.core.store.scalar(
            "SELECT COUNT(*) FROM remote_snapshots WHERE task_id = ?", (self.task_id,)
        )
        dry = sync.sync_task(
            self.core.store,
            self.gh,
            task_id=self.task_id,
            monitor_owner="other",
            dry_run=True,
        )
        snapshots_after = self.core.store.scalar(
            "SELECT COUNT(*) FROM remote_snapshots WHERE task_id = ?", (self.task_id,)
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(snapshots_before, snapshots_after)

    def test_merged_pr_archives_and_releases_leases(self) -> None:
        acquired = leases.acquire_work_leases(
            self.core.store, self.task_id, "worker", 300
        )
        self.fake.prs[0]["state"] = "closed"
        self.fake.prs[0]["mergedAt"] = "2026-01-02T00:00:00Z"
        result = sync.sync_task(
            self.core.store, self.gh, task_id=self.task_id, monitor_owner="cli:test"
        )
        self.assertTrue(result["merged"])
        task = self.core.store.one("SELECT * FROM tasks WHERE id = ?", (self.task_id,))
        self.assertEqual(task["stage"], "archived")
        self.assertEqual(task["outcome"], "merged")
        for lease in acquired:
            row = self.core.store.one(
                "SELECT status FROM resource_leases WHERE id = ?", (lease.id,)
            )
            self.assertEqual(row["status"], "released")


if __name__ == "__main__":
    unittest.main()
