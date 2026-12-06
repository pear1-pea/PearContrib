from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import plans, queue
from pearcontrib.attempts import consume_budget, fail_attempt, start_attempt
from pearcontrib.errors import BudgetExceeded, ValidationError
from pearcontrib.evidence import get_check, record_observation
from pearcontrib.reviews import create_review
from pearcontrib.service import Core
from pearcontrib.tasks import archive_task, create_task, get_task, update_task
from support import (
    FakeClock,
    make_check,
    make_grant,
    make_lease,
    make_plan,
    make_pull_request,
    make_repository,
    make_task,
    make_workspace,
)


class TaskLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.core = Core.open(Path(self.temporary.name) / "state", clock=FakeClock())
        self.repository_id = make_repository(self.core)

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_nonterminal_task_must_be_actionable_or_explicitly_blocked(self) -> None:
        with self.assertRaises(ValidationError):
            create_task(
                self.core.store,
                repository_id=self.repository_id,
                kind="feature",
                title="Missing action",
                stage="triaged",
                execution_status="idle",
            )
        blocked = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="docs",
            title="Waiting on upstream release",
            stage="triaged",
            execution_status="blocked",
            blocked_reason="Upstream API is not released",
        )
        self.assertEqual(get_task(self.core.store, blocked)["execution_status"], "blocked")

    def test_illegal_stage_transition_is_rejected(self) -> None:
        task_id = make_task(
            self.core, self.repository_id, stage="discovered", next_action="triage"
        )
        with self.assertRaises(ValidationError):
            update_task(self.core.store, task_id, stage="implementing")
        update_task(self.core.store, task_id, stage="triaged")
        self.assertEqual(get_task(self.core.store, task_id)["stage"], "triaged")

    def test_pr_creation_is_not_terminal_and_archiving_is_explicit(self) -> None:
        task_id = make_task(self.core, self.repository_id, stage="verifying")
        make_pull_request(self.core, task_id)
        task = get_task(self.core.store, task_id)
        self.assertEqual(task["stage"], "verifying")
        self.assertIsNone(task["outcome"])
        self.assertNotIn(task["execution_status"], ("completed", "cancelled"))

        update_task(self.core.store, task_id, stage="publishing", next_action="publish")
        update_task(self.core.store, task_id, stage="follow_up", next_action="watch")
        archive_task(self.core.store, task_id, outcome="merged")
        task = get_task(self.core.store, task_id)
        self.assertEqual(task["stage"], "archived")
        self.assertEqual(task["outcome"], "merged")
        self.assertEqual(task["execution_status"], "completed")
        with self.assertRaises(ValidationError):
            update_task(self.core.store, task_id, stage="planning")

    def test_failed_attempt_does_not_end_contribution_and_attempts_are_bounded(self) -> None:
        task_id = make_task(
            self.core,
            self.repository_id,
            stage="implementing",
            max_attempts=1,
        )
        lease = make_lease(self.core, task_id)[f"task:{task_id}"]
        attempt_id = start_attempt(self.core.store, task_id, lease.ref)
        fail_attempt(
            self.core.store,
            attempt_id,
            next_action="inspect failure and retry",
            lease=lease.ref,
        )
        task = get_task(self.core.store, task_id)
        self.assertEqual(task["execution_status"], "failed")
        self.assertIsNone(task["outcome"])
        self.assertNotEqual(task["stage"], "archived")
        self.assertEqual(task["next_action"], "inspect failure and retry")
        with self.assertRaises(BudgetExceeded):
            start_attempt(self.core.store, task_id, lease.ref)

    def test_implementation_requires_an_accepted_plan(self) -> None:
        task_id = make_task(
            self.core, self.repository_id, stage="planning", next_action="write plan"
        )
        with self.assertRaises(ValidationError):
            update_task(self.core.store, task_id, stage="implementing")
        make_plan(self.core, task_id)
        update_task(self.core.store, task_id, stage="implementing")
        self.assertEqual(get_task(self.core.store, task_id)["stage"], "implementing")

    def test_withdrawal_preserves_workspace_files(self) -> None:
        task_id = make_task(self.core, self.repository_id)
        workspace = make_workspace(self.core, task_id)
        workspace_path = Path(workspace.path)
        user_file = workspace_path / "user-changes.txt"
        user_file.write_text("keep me", encoding="utf-8")
        update_task(self.core.store, task_id, execution_status="paused")
        archive_task(self.core.store, task_id, outcome="withdrawn")
        self.assertTrue(user_file.is_file())
        self.assertEqual(user_file.read_text(encoding="utf-8"), "keep me")

    def test_plan_acceptance_requires_scope_and_criteria_then_supersedes_dependents(self) -> None:
        task_id = make_task(self.core, self.repository_id)
        with self.assertRaises(ValidationError):
            plans.create_plan(
                self.core.store, task_id=task_id, scope="   ", criteria=["works"]
            )
        plan_one = make_plan(self.core, task_id)
        workspace = make_workspace(self.core, task_id)
        check_id = make_check(self.core, task_id, plan_one, workspace.fingerprint)
        create_review(
            self.core.store,
            task_id=task_id,
            plan_id=plan_one,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=workspace.fingerprint,
        )
        observation_id = record_observation(
            self.core.store,
            task_id=task_id,
            category="dedup",
            statement="No duplicate issue",
            source="gh",
            subject_fingerprint=workspace.fingerprint,
            plan_id=plan_one,
        )
        grant_id = make_grant(
            self.core,
            self.repository_id,
            task_id=task_id,
            plan_id=plan_one,
            actions=("push", "create_pr"),
        )
        plan_two = make_plan(
            self.core,
            task_id,
            criteria=[{"statement": "Revised behavior", "check_kind": "acceptance"}],
            scope="Revised narrow scope",
        )
        self.assertEqual(get_check(self.core.store, check_id)["status"], "stale")
        review = self.core.store.one(
            "SELECT * FROM reviews WHERE task_id = ? ORDER BY created_at DESC", (task_id,)
        )
        self.assertEqual(review["status"], "stale")
        self.assertEqual(
            self.core.store.one("SELECT current FROM evidence WHERE id = ?", (observation_id,))[
                "current"
            ],
            0,
        )
        grant = self.core.store.one("SELECT * FROM grants WHERE id = ?", (grant_id,))
        self.assertIsNotNone(grant["revoked_at"])
        self.assertEqual(plans.current_plan(self.core.store, task_id)["id"], plan_two)
        self.assertEqual(
            self.core.store.one("SELECT status FROM plans WHERE id = ?", (plan_one,))[
                "status"
            ],
            "superseded",
        )

    def test_new_workspace_fingerprint_invalidates_old_check(self) -> None:
        task_id = make_task(self.core, self.repository_id)
        plan_id = make_plan(self.core, task_id)
        first = make_workspace(self.core, task_id)
        check_id = make_check(self.core, task_id, plan_id, first.fingerprint)
        self.assertEqual(get_check(self.core.store, check_id)["status"], "passed")
        second = make_workspace(self.core, task_id, head_sha="c" * 40)
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        stale = get_check(self.core.store, check_id)
        self.assertEqual(stale["status"], "stale")
        self.assertIn("fingerprint", stale["status_reason"])

    def test_queue_uses_priority_order(self) -> None:
        low = make_task(
            self.core, self.repository_id, stage="triaged", priority=200, title="Low"
        )
        high = make_task(
            self.core, self.repository_id, stage="triaged", priority=10, title="High"
        )
        queue.enqueue_task(self.core.store, low, next_action="investigate low")
        queue.enqueue_task(self.core.store, high, next_action="investigate high")
        self.assertEqual(queue.next_queued_task(self.core.store)["id"], high)

    def test_queue_claim_acquires_worker_and_task_leases(self) -> None:
        task_id = make_task(
            self.core, self.repository_id, stage="triaged", next_action="investigate"
        )
        queue.enqueue_task(self.core.store, task_id, next_action="investigate")
        claimed = queue.claim_next_queued_task(
            self.core.store, owner="worker", ttl_seconds=60
        )
        self.assertIsNotNone(claimed)
        claimed_task, acquired = claimed
        self.assertEqual(claimed_task, task_id)
        self.assertEqual(
            {lease.resource for lease in acquired},
            {"heavy-worker", f"task:{task_id}"},
        )
        self.assertEqual(get_task(self.core.store, task_id)["execution_status"], "running")
        self.assertIsNone(
            queue.claim_next_queued_task(self.core.store, owner="worker-2", ttl_seconds=60)
        )

    def test_spend_budget_is_bounded(self) -> None:
        task_id = make_task(self.core, self.repository_id, budget_cents=100)
        self.assertEqual(consume_budget(self.core.store, task_id, 60), 60)
        with self.assertRaises(BudgetExceeded):
            consume_budget(self.core.store, task_id, 50)
        self.assertEqual(
            int(
                self.core.store.one(
                    "SELECT spent_cents FROM tasks WHERE id = ?", (task_id,)
                )["spent_cents"]
            ),
            60,
        )


if __name__ == "__main__":
    unittest.main()
