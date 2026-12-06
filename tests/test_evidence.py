from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import evidence, plans, reviews
from pearcontrib.errors import ValidationError
from pearcontrib.service import Core
from support import (
    FakeClock,
    make_log,
    make_plan,
    make_repository,
    make_task,
    make_workspace,
)


class CheckEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.core = Core.open(Path(self.temporary.name) / "state", clock=FakeClock())
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(self.core, self.repository_id)
        self.plan_id = make_plan(self.core, self.task_id)
        self.fingerprint = make_workspace(self.core, self.task_id).fingerprint

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_command_proof_is_required_for_pass_or_fail(self) -> None:
        with self.assertRaises(ValidationError):
            evidence.record_check(
                self.core.store,
                task_id=self.task_id,
                plan_id=self.plan_id,
                name="no proof",
                kind="acceptance",
                status="passed",
                exit_code=0,
                subject_fingerprint=self.fingerprint,
            )
        with self.assertRaises(ValidationError):
            evidence.record_check(
                self.core.store,
                task_id=self.task_id,
                plan_id=self.plan_id,
                name="no log",
                kind="acceptance",
                status="passed",
                commands=["python3 -m unittest"],
                exit_code=0,
                subject_fingerprint=self.fingerprint,
            )
        with self.assertRaises(ValidationError):
            evidence.record_check(
                self.core.store,
                task_id=self.task_id,
                plan_id=self.plan_id,
                name="missing artifact",
                kind="acceptance",
                status="passed",
                commands=["python3 -m unittest"],
                exit_code=0,
                log_artifact_id="art_does_not_exist",
                subject_fingerprint=self.fingerprint,
            )

    def test_exit_code_and_reason_consistency(self) -> None:
        log_id = make_log(self.core)
        with self.assertRaises(ValidationError):
            evidence.record_check(
                self.core.store,
                task_id=self.task_id,
                plan_id=self.plan_id,
                name="bad failed",
                kind="test",
                status="failed",
                commands=["false"],
                exit_code=0,
                log_artifact_id=log_id,
                subject_fingerprint=self.fingerprint,
            )
        with self.assertRaises(ValidationError):
            evidence.record_check(
                self.core.store,
                task_id=self.task_id,
                plan_id=self.plan_id,
                name="blocked without reason",
                kind="test",
                status="blocked",
                subject_fingerprint=self.fingerprint,
            )

    def test_prose_is_recorded_as_evidence_not_as_check_proof(self) -> None:
        evidence.record_conclusion(
            self.core.store,
            task_id=self.task_id,
            statement="All tests surely pass",
            source="agent",
        )
        self.assertEqual(evidence.list_checks(self.core.store, self.task_id), [])
        self.assertEqual(len(evidence.list_evidence(self.core.store, self.task_id)), 1)

    def test_environment_failure_is_not_a_valid_bug_reproduction(self) -> None:
        log_id = make_log(self.core)
        check_id = evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            name="baseline reproduction",
            kind="baseline",
            status="failed",
            expected="fail",
            commands=["python3 -m unittest tests.test_bug"],
            exit_code=1,
            log_artifact_id=log_id,
            environment_failure=True,
            subject_fingerprint=self.fingerprint,
        )
        check = evidence.get_check(self.core.store, check_id)
        self.assertFalse(evidence.check_satisfies_expectation(check, "fail"))

    def test_failed_expectation_requires_explicit_target_classification(self) -> None:
        log_id = make_log(self.core)
        unclassified = evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            name="unclassified baseline",
            kind="baseline",
            status="failed",
            expected="fail",
            commands=["python3 -m unittest tests.test_bug"],
            exit_code=1,
            log_artifact_id=log_id,
            subject_fingerprint=self.fingerprint,
        )
        classified_bootstrap = evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            name="bootstrap baseline",
            kind="baseline",
            status="failed",
            expected="fail",
            commands=["python3 -m unittest tests.test_bug"],
            exit_code=1,
            log_artifact_id=log_id,
            subject_fingerprint=self.fingerprint,
            metadata={"failure_class": "bootstrap"},
        )
        target = evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=self.plan_id,
            name="target baseline",
            kind="baseline",
            status="failed",
            expected="fail",
            commands=["python3 -m unittest tests.test_bug"],
            exit_code=1,
            log_artifact_id=log_id,
            subject_fingerprint=self.fingerprint,
            metadata={"failure_class": "target_failure"},
        )
        self.assertFalse(
            evidence.check_satisfies_expectation(
                evidence.get_check(self.core.store, unclassified), "fail"
            )
        )
        self.assertFalse(
            evidence.check_satisfies_expectation(
                evidence.get_check(self.core.store, classified_bootstrap), "fail"
            )
        )
        self.assertTrue(
            evidence.check_satisfies_expectation(
                evidence.get_check(self.core.store, target), "fail"
            )
        )

    def test_evidence_supersede_keeps_history(self) -> None:
        evidence_id = evidence.record_unknown(
            self.core.store,
            task_id=self.task_id,
            statement="Unclear whether the API supports streaming",
            source="inspection",
        )
        evidence.supersede_evidence(
            self.core.store,
            evidence_id,
            "resolved by reading the implementation",
        )
        row = self.core.store.one("SELECT * FROM evidence WHERE id = ?", (evidence_id,))
        self.assertEqual(row["current"], 0)
        self.assertEqual(row["supersede_reason"], "resolved by reading the implementation")
        self.assertEqual(evidence.list_evidence(self.core.store, self.task_id, current_only=True), [])

    def test_review_requires_current_accepted_plan(self) -> None:
        draft = plans.create_plan(
            self.core.store,
            task_id=self.task_id,
            scope="Draft scope",
            criteria=["Draft criterion"],
        )
        with self.assertRaises(ValidationError):
            reviews.create_review(
                self.core.store,
                task_id=self.task_id,
                plan_id=draft,
                reviewer="maintainer",
                decision="approved",
                subject_fingerprint=self.fingerprint,
            )


if __name__ == "__main__":
    unittest.main()
