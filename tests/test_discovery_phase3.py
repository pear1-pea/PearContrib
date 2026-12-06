from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import discovery
from pearcontrib.github import GhClient
from pearcontrib.repositories import assess_candidate, get_candidate
from pearcontrib.service import Core
from phase2_support import FakeGh, Phase2Runner
from support import FakeClock


class IssueScreeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.core = Core.open(
            Path(self.temporary.name) / "state", clock=FakeClock(), recover_on_open=False
        )
        self.fake = FakeGh()
        self.fake.issue_search_results = [
            {
                "number": 11,
                "title": "Crash on startup",
                "state": "open",
                "url": "https://example.invalid/issues/11",
                "labels": [{"name": "bug"}],
                "assignees": [],
                "comments": 3,
                "updated_at": "2026-01-01T00:00:00Z",
            },
            {
                "number": 12,
                "title": "Docs typo",
                "state": "open",
                "url": "https://example.invalid/issues/12",
                "labels": [{"name": "docs"}],
                "assignees": [{"login": "maintainer"}],
                "comments": 0,
                "updated_at": "2026-01-02T00:00:00Z",
            },
        ]
        self.gh = GhClient(Phase2Runner(self.fake))

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_screening_is_bounded_and_does_not_claim_availability(self) -> None:
        result = discovery.screen_issues(
            self.core.store,
            self.gh,
            owner="acme",
            name="widget",
            query="startup",
            limit=1,
        )
        self.assertTrue(result["complete"])
        self.assertTrue(result["not_availability_proof"])
        self.assertEqual(len(result["candidates"]), 1)
        candidate = result["candidates"][0]
        self.assertFalse(candidate["screening"]["has_assignee"])
        self.assertIn("not proof", candidate["screening"]["note"])
        self.assertTrue((result["candidates"][0]["candidate_id"]).startswith("cand_"))

        listing = discovery.candidate_listing(
            self.core.store, result["repository_id"]
        )
        self.assertEqual(len(listing), 1)
        detail = discovery.candidate_detail(self.core.store, listing[0]["id"])
        self.assertEqual(detail["id"], listing[0]["id"])
        assess_candidate(
            self.core.store,
            listing[0]["id"],
            verdict="revisit",
            rationale="waiting for maintainer clarification",
            revisit_after="2026-02-01T00:00:00+00:00",
        )
        self.assertEqual(get_candidate(self.core.store, listing[0]["id"])["status"], "revisit")


if __name__ == "__main__":
    unittest.main()
