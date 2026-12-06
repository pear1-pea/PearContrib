from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib.repositories import assess_candidate, candidate_is_ready
from pearcontrib.service import Core
from support import FakeClock, make_candidate, make_repository


class CandidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.core = Core.open(Path(self.temporary.name) / "state", clock=FakeClock())
        self.repository_id = make_repository(self.core)

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_readiness_requires_explicit_assessment(self) -> None:
        candidate_id = make_candidate(
            self.core,
            self.repository_id,
            metadata={"assignee": None, "state": "open"},
        )
        self.assertFalse(candidate_is_ready(self.core.store, candidate_id))
        assess_candidate(
            self.core.store,
            candidate_id,
            verdict="needs_investigation",
            rationale="Not enough context yet",
        )
        self.assertFalse(candidate_is_ready(self.core.store, candidate_id))
        assess_candidate(
            self.core.store,
            candidate_id,
            verdict="ready",
            rationale="Reproducible and within scope",
        )
        self.assertTrue(candidate_is_ready(self.core.store, candidate_id))

    def test_rejection_is_explicit_and_historical(self) -> None:
        candidate_id = make_candidate(self.core, self.repository_id)
        assess_candidate(
            self.core.store,
            candidate_id,
            verdict="reject",
            rationale="Already fixed in main",
        )
        row = self.core.store.one("SELECT * FROM candidates WHERE id = ?", (candidate_id,))
        self.assertEqual(row["status"], "rejected")
        assessments = self.core.store.all(
            "SELECT * FROM candidate_assessments WHERE candidate_id = ?", (candidate_id,)
        )
        self.assertEqual(len(assessments), 1)

    def test_revisit_defers_with_timestamp(self) -> None:
        candidate_id = make_candidate(self.core, self.repository_id)
        assess_candidate(
            self.core.store,
            candidate_id,
            verdict="revisit",
            rationale="Maintainer is considering a design change",
            revisit_after="2026-02-01T00:00:00.000000+00:00",
        )
        row = self.core.store.one("SELECT * FROM candidates WHERE id = ?", (candidate_id,))
        self.assertEqual(row["status"], "revisit")
        self.assertEqual(row["revisit_after"], "2026-02-01T00:00:00.000000+00:00")
        self.assertFalse(candidate_is_ready(self.core.store, candidate_id))


if __name__ == "__main__":
    unittest.main()
