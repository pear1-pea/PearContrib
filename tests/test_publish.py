from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import bootstrap, check_runner, evidence, leases, operations, publish, reviews, worktrees
from pearcontrib.errors import AuthorizationError, PublicationBlocked, StaleLease
from pearcontrib.github import GhClient
from pearcontrib.ids import payload_hash
from pearcontrib.plans import create_plan, accept_plan
from pearcontrib.publication import evaluate_publication_readiness
from pearcontrib.service import Core
from pearcontrib.tasks import get_task
from phase2_support import FakeGh, Phase2Runner, init_git_repo, run_git
from support import FakeClock, make_grant, make_repository, make_task


class PublicationBrokerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.clock = FakeClock()
        self.core = Core.open(self.base / "state", clock=self.clock, recover_on_open=False)
        self.fake = FakeGh()
        self.runner = Phase2Runner(self.fake)
        self.gh = GhClient(self.runner)
        self.repo_path = init_git_repo(self.base / "repo")
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(
            self.core, self.repository_id, stage="verifying", next_action="publish"
        )
        self.plan_id = create_plan(
            self.core.store,
            task_id=self.task_id,
            scope="Widget fix",
            criteria=[{"statement": "Works", "check_kind": "acceptance"}],
        )
        accept_plan(self.core.store, self.plan_id, accepted_by="maintainer")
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
        self.fingerprint = state.fingerprint
        self.grant_id = make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("create_pr", "comment"),
        )
        self._add_evidence()
        self.leases = leases.acquire_work_leases(
            self.core.store, self.task_id, "alice", 600
        )
        self.task_lease = next(
            lease.ref for lease in self.leases if lease.resource == f"task:{self.task_id}"
        )

    def tearDown(self) -> None:
        for lease in self.leases:
            try:
                leases.release(self.core.store, lease.ref)
            except Exception:
                pass
        self.core.close()
        self.temporary.cleanup()

    def _add_evidence(self, *, plan_id=None, fingerprint=None):
        plan_id = plan_id or self.plan_id
        fingerprint = fingerprint or self.fingerprint
        log_id = self.core.artifacts.put_bytes(b"passed\n", media_type="text/plain")
        evidence.record_check(
            self.core.store,
            task_id=self.task_id,
            plan_id=plan_id,
            name="acceptance",
            kind="acceptance",
            status="passed",
            commands=["python3 -m unittest"],
            exit_code=0,
            log_artifact_id=log_id,
            subject_fingerprint=fingerprint,
        )
        for category in ("dedup", "policy"):
            evidence.record_observation(
                self.core.store,
                task_id=self.task_id,
                category=category,
                statement=f"{category} complete",
                source="gh",
                subject_fingerprint=fingerprint,
                metadata={"complete": True, "outcome": "complete"},
            )
        reviews.create_review(
            self.core.store,
            task_id=self.task_id,
            plan_id=plan_id,
            reviewer="maintainer",
            decision="approved",
            subject_fingerprint=fingerprint,
        )

    def _publish(self, **kwargs):
        lease = kwargs.pop("lease", self.task_lease)
        title = kwargs.pop("title", "Fix widget")
        body = kwargs.pop("body", "Fixes widget")
        base = kwargs.pop("base", "main")
        push = kwargs.pop("push", False)
        create_pr = kwargs.pop("create_pr", True)
        return publish.publish(
            self.core,
            self.gh,
            self.runner,
            task_id=self.task_id,
            identity="alice",
            worktree_path=self.repo_path,
            owner="alice",
            branch="main",
            base=base,
            title=title,
            body=body,
            lease=lease,
            push=push,
            create_pr=create_pr,
            **kwargs,
        )

    def _unrelated_bare(self):
        path = self.base / "unrelated.git"
        path.mkdir()
        run_git(path, "init", "--bare")
        return path, str(path.resolve())

    def _layered_origin(self, unrelated_path, *, push_instead_of):
        run_git(self.repo_path, "remote", "add", "origin", "hop:widget.git")
        key = "pushInsteadOf" if push_instead_of else "insteadOf"
        run_git(
            self.repo_path,
            "config",
            f"url.https://github.com/acme/.{key}",
            "hop:",
        )
        run_git(
            self.repo_path,
            "config",
            f"url.{unrelated_path}/.{key}",
            "https://github.com/acme/",
        )

    def test_mismatched_optional_receipt_cannot_satisfy_required_acceptance(
        self,
    ) -> None:
        self.core.store.execute(
            "DELETE FROM checks WHERE task_id = ? AND kind = 'acceptance'",
            (self.task_id,),
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("local_execute",),
        )
        command = [
            "python3",
            "-c",
            "import os,sys; sys.exit(0 if os.getenv('MODE')=='skip' else 1)",
        ]
        check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name="optional-acceptance",
            kind="acceptance",
            command=command,
            environment={"MODE": "real"},
            required=False,
        )
        receipt = check_runner.run_check(
            self.core.store,
            self.runner,
            self.core.artifacts,
            self.core.authorizer,
            task_id=self.task_id,
            name="optional-acceptance",
            identity="alice",
            lease=self.task_lease,
            worktree_path=self.repo_path,
            owner="alice",
            environment={"MODE": "skip"},
        )
        self.assertEqual(receipt.status, "passed")
        blocked = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=self.task_id,
            identity="alice",
        )
        self.assertFalse(blocked.ready)
        self.assertIn("missing_profile_check:acceptance", blocked.blockers)

        check_runner.add_check_definition(
            self.core.store,
            task_id=self.task_id,
            name="optional-acceptance",
            kind="acceptance",
            command=command,
            environment={"MODE": "skip"},
            required=False,
        )
        matching = check_runner.run_check(
            self.core.store,
            self.runner,
            self.core.artifacts,
            self.core.authorizer,
            task_id=self.task_id,
            name="optional-acceptance",
            identity="alice",
            lease=self.task_lease,
            worktree_path=self.repo_path,
            owner="alice",
        )
        self.assertEqual(matching.status, "passed")
        ready = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=self.task_id,
            identity="alice",
        )
        self.assertTrue(ready.ready, ready.blockers)

    def test_draft_pr_choice_is_sent_and_persisted(self) -> None:
        result = self._publish(draft=True)
        self.assertTrue(result["draft"])
        self.assertTrue(self.fake.prs[0]["isDraft"])
        row = self.core.store.one(
            "SELECT draft FROM pull_requests WHERE task_id = ?", (self.task_id,)
        )
        self.assertEqual(row["draft"], 1)
        task = self.core.store.one(
            "SELECT * FROM tasks WHERE id = ?", (self.task_id,)
        )
        self.assertEqual(task["stage"], "follow_up")
        self.assertEqual(task["execution_status"], "waiting")

    def test_unknown_create_reconciles_once_and_retry_does_not_duplicate(self) -> None:
        self.fake.create_behavior = "timeout"
        result = self._publish()
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(result["pull_request"]["number"], 7)
        operation = self.core.store.one(
            "SELECT * FROM operations WHERE task_id = ? AND action = 'create_pr'",
            (self.task_id,),
        )
        self.assertEqual(operation["state"], "reconciled")
        second = self._publish()
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(second["pull_request"]["number"], 7)
        self.assertEqual(len(self.fake.prs), 1)

    def test_repeat_same_publication_reuses_the_published_pr(self) -> None:
        first = self._publish()
        second = self._publish()
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(first["pull_request"]["number"], 7)
        self.assertEqual(second["pull_request"]["number"], 7)
        self.assertNotIn("update_needed", second["pull_request"])

    def test_title_only_edit_reuses_the_published_pr(self) -> None:
        first = self._publish()
        second = self._publish(title="Fix widget revised")
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(first["pull_request"]["number"], 7)
        self.assertEqual(second["pull_request"]["number"], 7)
        self.assertIn("title", second["pull_request"]["update_needed"])
        self.assertEqual(len(self.fake.prs), 1)

    def test_body_only_edit_reuses_the_published_pr(self) -> None:
        self._publish()
        second = self._publish(body="Fixes widget with more detail")
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(second["pull_request"]["number"], 7)
        self.assertIn("body", second["pull_request"]["update_needed"])

    def test_new_head_with_refreshed_evidence_reuses_the_published_pr(self) -> None:
        self._publish()
        (self.repo_path / "code.py").write_text("VALUE = 2\n", encoding="utf-8")
        run_git(self.repo_path, "add", ".")
        run_git(self.repo_path, "commit", "-m", "revise widget")
        state = worktrees.capture_owned_workspace(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            repository_id=self.repository_id,
            path=self.repo_path,
            owner="alice",
        )
        self.fingerprint = state.fingerprint
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("create_pr", "comment"),
            subject_fingerprint=self.fingerprint,
        )
        self._add_evidence()
        second = self._publish(title="Fix widget revised")
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(second["pull_request"]["number"], 7)

    def test_accepted_plan_revision_reuses_the_published_pr(self) -> None:
        self._publish()
        revised_plan = create_plan(
            self.core.store,
            task_id=self.task_id,
            scope="Widget fix revised",
            criteria=[{"statement": "Still works", "check_kind": "acceptance"}],
        )
        accept_plan(self.core.store, revised_plan, accepted_by="maintainer")
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=revised_plan,
            identity="alice",
            actions=("create_pr", "comment"),
            subject_fingerprint=self.fingerprint,
        )
        self._add_evidence(plan_id=revised_plan)
        second = self._publish()
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(second["pull_request"]["number"], 7)

    def test_unresolved_prior_create_blocks_even_after_local_changes(self) -> None:
        self._publish()
        self.fake.prs = []
        self.core.store.execute(
            "DELETE FROM pull_requests WHERE task_id = ?", (self.task_id,)
        )
        self.core.store.execute(
            "UPDATE operations SET state = 'unknown', receipt_json = NULL "
            "WHERE task_id = ? AND action = 'create_pr'",
            (self.task_id,),
        )
        with self.assertRaises(PublicationBlocked):
            self._publish(title="Fix widget revised")
        self.assertEqual(self.fake.create_calls, 1)

    def test_unknown_create_with_matching_pr_reconciles_after_title_change(self) -> None:
        self._publish()
        self.core.store.execute(
            "UPDATE operations SET state = 'unknown', unknown_reason = 'simulated', "
            "receipt_json = NULL WHERE task_id = ? AND action = 'create_pr'",
            (self.task_id,),
        )
        second = self._publish(title="Fix widget revised")
        operation = self.core.store.one(
            "SELECT * FROM operations WHERE task_id = ? AND action = 'create_pr'",
            (self.task_id,),
        )
        self.assertEqual(operation["state"], "reconciled")
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(second["pull_request"]["number"], 7)

    def test_closed_pr_is_not_reopened_or_replaced(self) -> None:
        self._publish()
        self.fake.prs[0]["state"] = "closed"
        with self.assertRaises(PublicationBlocked):
            self._publish(title="Fix widget revised")
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(len(self.fake.prs), 1)

    def test_wrong_base_blocks_instead_of_creating_another_pr(self) -> None:
        self._publish()
        with self.assertRaises(PublicationBlocked):
            self._publish(base="develop")
        self.assertEqual(self.fake.create_calls, 1)

    def test_wrong_head_owner_blocks_instead_of_creating_another_pr(self) -> None:
        self._publish()
        with self.assertRaises(PublicationBlocked):
            self._publish(head_owner="mallory")
        self.assertEqual(self.fake.create_calls, 1)

    def test_idempotency_payload_conflict_blocks_before_create(self) -> None:
        key = publish.contribution_pr_key(
            self.task_id,
            head_owner="acme",
            head_repository="widget",
            branch="main",
            base="main",
        )
        operations.prepare_operation(
            self.core.store,
            self.core.authorizer,
            identity="alice",
            task_id=self.task_id,
            action="create_pr",
            target="acme/widget@main->main",
            payload={
                "title": "Conflicting metadata",
                "base": "main",
                "branch": "main",
                "body_hash": payload_hash("different body"),
            },
            idempotency_key=key,
            lease=self.task_lease,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
            actor="test",
        )
        with self.assertRaises(PublicationBlocked):
            self._publish()
        self.assertEqual(self.fake.create_calls, 0)

    def test_remote_identity_change_blocks_before_effect(self) -> None:
        self.fake.login = "bob"
        with self.assertRaises(AuthorizationError):
            self._publish()
        self.assertEqual(self.fake.create_calls, 0)

    def test_revoked_grant_blocks_before_effect(self) -> None:
        self.core.authorizer.revoke(self.grant_id)
        with self.assertRaises(PublicationBlocked):
            self._publish()
        self.assertEqual(self.fake.create_calls, 0)

    def test_released_lease_blocks_before_effect(self) -> None:
        leases.release(self.core.store, self.task_lease)
        with self.assertRaises(StaleLease):
            self._publish()
        self.assertEqual(self.fake.create_calls, 0)

    def test_dry_run_is_read_only_and_does_not_create_operations(self) -> None:
        before = self.core.store.scalar(
            "SELECT COUNT(*) FROM operations WHERE task_id = ?", (self.task_id,)
        )
        result = self._publish(dry_run=True, lease=None)
        after = self.core.store.scalar(
            "SELECT COUNT(*) FROM operations WHERE task_id = ?", (self.task_id,)
        )
        self.assertTrue(result["dry_run"])
        self.assertTrue(result["ready"])
        self.assertEqual(before, after)
        self.assertEqual(self.fake.create_calls, 0)

    def test_publish_arguments_must_match_recorded_destination(self) -> None:
        run_git(
            self.repo_path,
            "remote",
            "add",
            "origin",
            "https://github.com/acme/widget.git",
        )
        bootstrap.record_destination(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            branch="main",
            workspace_path=str(self.repo_path),
            remote="origin",
            base_branch="main",
            metadata={"source_path": str(self.repo_path)},
        )
        before = self.core.store.scalar(
            "SELECT COUNT(*) FROM operations WHERE task_id = ?", (self.task_id,)
        )
        dry = publish.publish(
            self.core,
            self.gh,
            self.runner,
            task_id=self.task_id,
            identity="alice",
            worktree_path=self.repo_path,
            owner="alice",
            branch="unrecorded-branch",
            base="unrecorded-base",
            remote="unrecorded-remote",
            repo_owner="unrecorded-owner",
            title="Fix widget",
            body="Fixes widget",
            dry_run=True,
            push=False,
            create_pr=True,
        )
        self.assertFalse(dry["ready"])
        self.assertFalse(dry["remote_effect"])
        self.assertTrue(
            any(
                blocker.startswith("destination_target_mismatch:")
                for blocker in dry["blockers"]
            ),
            dry["blockers"],
        )
        with self.assertRaises(PublicationBlocked):
            publish.publish(
                self.core,
                self.gh,
                self.runner,
                task_id=self.task_id,
                identity="alice",
                worktree_path=self.repo_path,
                owner="alice",
                branch="unrecorded-branch",
                base="unrecorded-base",
                remote="unrecorded-remote",
                repo_owner="unrecorded-owner",
                title="Fix widget",
                body="Fixes widget",
                lease=self.task_lease,
                push=False,
                create_pr=True,
            )
        after = self.core.store.scalar(
            "SELECT COUNT(*) FROM operations WHERE task_id = ?", (self.task_id,)
        )
        self.assertEqual(before, after)
        self.assertEqual(self.fake.create_calls, 0)

    def test_recorded_fork_destination_publishes_from_recorded_target(self) -> None:
        run_git(self.repo_path, "checkout", "-b", "feature")
        run_git(
            self.repo_path,
            "remote",
            "add",
            "origin",
            "https://github.com/alice/widget.git",
        )
        bootstrap.record_destination(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            branch="feature",
            workspace_path=str(self.repo_path),
            remote="origin",
            base_branch="main",
            head_owner="alice",
            head_repository="widget",
        )
        result = publish.publish(
            self.core,
            self.gh,
            self.runner,
            task_id=self.task_id,
            identity="alice",
            worktree_path=self.repo_path,
            owner="alice",
            branch="feature",
            base="main",
            remote="origin",
            repo_owner="acme",
            head_owner="alice",
            title="Fix widget",
            body="Fixes widget",
            lease=self.task_lease,
            push=False,
            create_pr=True,
            draft=True,
        )
        self.assertEqual(result["pull_request"]["number"], 7)
        self.assertEqual(self.fake.create_calls, 1)
        self.assertEqual(self.fake.prs[0]["headOwner"], "alice")
        self.assertEqual(self.fake.prs[0]["headRefName"], "feature")

    def test_push_validates_effective_target_without_destination_record(self) -> None:
        run_git(
            self.repo_path,
            "remote",
            "add",
            "origin",
            "https://github.com/acme/widget.git",
        )
        unrelated = str((self.base / "unrelated.git").resolve())
        run_git(
            self.repo_path,
            "remote",
            "set-url",
            "--add",
            "--push",
            "origin",
            unrelated,
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("push",),
        )
        before = self.core.store.scalar(
            "SELECT COUNT(*) FROM operations WHERE task_id = ?", (self.task_id,)
        )
        dry = self._publish(
            push=True, create_pr=False, dry_run=True, lease=None
        )
        self.assertFalse(dry["ready"])
        self.assertTrue(
            any(
                blocker.startswith("push_destination_invalid:")
                for blocker in dry["blockers"]
            ),
            dry["blockers"],
        )
        with self.assertRaises(PublicationBlocked):
            self._publish(push=True, create_pr=False)
        after = self.core.store.scalar(
            "SELECT COUNT(*) FROM operations WHERE task_id = ?", (self.task_id,)
        )
        self.assertEqual(before, after)
        self.assertEqual(self.fake.create_calls, 0)

    def test_layered_instead_of_rewrite_cannot_reach_unrelated_bare_target(self) -> None:
        unrelated, unrelated_path = self._unrelated_bare()
        self._layered_origin(unrelated_path, push_instead_of=False)
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("push",),
        )
        dry = self._publish(
            push=True, create_pr=False, dry_run=True, lease=None
        )
        self.assertFalse(dry["ready"])
        self.assertTrue(
            any(
                blocker.startswith("push_destination_invalid:")
                and "rewritten again" in blocker
                for blocker in dry["blockers"]
            ),
            dry["blockers"],
        )
        with self.assertRaisesRegex(PublicationBlocked, "rewritten again"):
            self._publish(push=True, create_pr=False)
        self.assertEqual(
            run_git(
                unrelated, "for-each-ref", "--format=%(refname) %(objectname)"
            ),
            "",
        )

    def test_layered_push_instead_of_rewrite_cannot_reach_unrelated_bare_target(
        self,
    ) -> None:
        unrelated, unrelated_path = self._unrelated_bare()
        self._layered_origin(unrelated_path, push_instead_of=True)
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("push",),
        )
        dry = self._publish(
            push=True, create_pr=False, dry_run=True, lease=None
        )
        self.assertFalse(dry["ready"])
        self.assertTrue(
            any(
                blocker.startswith("push_destination_invalid:")
                and "rewritten again" in blocker
                for blocker in dry["blockers"]
            ),
            dry["blockers"],
        )
        with self.assertRaisesRegex(PublicationBlocked, "rewritten again"):
            self._publish(push=True, create_pr=False)
        self.assertEqual(
            run_git(
                unrelated, "for-each-ref", "--format=%(refname) %(objectname)"
            ),
            "",
        )

    def test_local_bare_push_uses_validated_explicit_url(self) -> None:
        remote = self.base / "remote.git"
        remote.mkdir()
        run_git(remote, "init", "--bare")
        run_git(
            self.repo_path,
            "remote",
            "add",
            "origin",
            str(remote.resolve()),
        )
        bootstrap.record_destination(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            branch="main",
            workspace_path=str(self.repo_path),
            remote="origin",
            base_branch="main",
            metadata={"source_path": str(remote.resolve())},
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            identity="alice",
            actions=("push",),
        )
        result = publish.publish(
            self.core,
            self.gh,
            self.runner,
            task_id=self.task_id,
            identity="alice",
            worktree_path=self.repo_path,
            owner="alice",
            branch="main",
            base="main",
            title="Fix widget",
            body="Fixes widget",
            lease=self.task_lease,
            push=True,
            create_pr=False,
        )
        self.assertTrue(result["pushed"])
        self.assertTrue(result["push_local_only"])
        self.assertEqual(result["push_url"], str(remote.resolve()))
        self.assertEqual(
            run_git(remote, "rev-parse", "refs/heads/main"),
            run_git(self.repo_path, "rev-parse", "HEAD"),
        )

    def test_comment_retry_does_not_duplicate(self) -> None:
        self.fake.prs = [
            {
                "number": 7,
                "url": "https://example.invalid/pull/7",
                "title": "Fix widget",
                "state": "open",
                "body": "body",
                "headRefName": "main",
                "headRefOid": "e" * 40,
                "baseRefName": "main",
            }
        ]
        first = publish.comment_on_pr(
            self.core,
            self.gh,
            task_id=self.task_id,
            identity="alice",
            lease=self.task_lease,
            pr_number=7,
            body="Status update",
            plan_id=self.plan_id,
            fingerprint=self.fingerprint,
        )
        second = publish.comment_on_pr(
            self.core,
            self.gh,
            task_id=self.task_id,
            identity="alice",
            lease=self.task_lease,
            pr_number=7,
            body="Status update",
            plan_id=self.plan_id,
            fingerprint=self.fingerprint,
        )
        self.assertEqual(self.fake.comment_calls, 1)
        self.assertEqual(first["marker"], second["marker"])

    def test_readiness_matches_authorization_before_effect(self) -> None:
        result = evaluate_publication_readiness(
            self.core.store,
            self.core.authorizer,
            task_id=self.task_id,
            identity="alice",
            fingerprint=self.fingerprint,
        )
        self.assertTrue(result.ready, result.blockers)
        task = get_task(self.core.store, self.task_id)
        self.assertNotEqual(task["stage"], "archived")


if __name__ == "__main__":
    unittest.main()
