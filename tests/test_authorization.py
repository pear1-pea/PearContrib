from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib.errors import AuthorizationError, ValidationError
from pearcontrib.repositories import update_repository
from pearcontrib.service import Core
from support import (
    FakeClock,
    make_grant,
    make_plan,
    make_repository,
    make_task,
    make_workspace,
)


class AuthorizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.core = Core.open(Path(self.temporary.name) / "state", clock=self.clock)
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(self.core, self.repository_id)
        self.plan_id = make_plan(self.core, self.task_id)
        self.fingerprint = make_workspace(self.core, self.task_id).fingerprint

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def require(self, action: str, **kwargs):
        return self.core.authorizer.require(
            identity=kwargs.pop("identity", "alice"),
            action=action,
            repository_id=kwargs.pop("repository_id", self.repository_id),
            task_id=kwargs.pop("task_id", self.task_id),
            plan_id=kwargs.pop("plan_id", None),
            subject_fingerprint=kwargs.pop("subject_fingerprint", None),
            **kwargs,
        )

    def test_default_is_read_only(self) -> None:
        self.assertTrue(self.require("read").read_only)
        for action in ("local_execute", "commit", "push", "create_pr", "comment"):
            with self.assertRaises(AuthorizationError):
                self.require(action)

    def test_deliver_never_implies_merge_force_push_or_delete(self) -> None:
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            actions=("deliver",),
        )
        for allowed in ("commit", "fork", "push", "create_pr", "comment", "rerun_ci"):
            self.assertFalse(self.require(allowed).read_only)
        for denied in ("merge", "force_push", "delete"):
            with self.assertRaises(AuthorizationError):
                self.require(denied)

    def test_expired_revoked_and_wrong_identity_grants_fail(self) -> None:
        expired = make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            actions=("push",),
            expires_at="2026-01-01T12:00:30.000000+00:00",
        )
        self.clock.advance(31)
        with self.assertRaises(AuthorizationError):
            self.require("push")
        self.core.authorizer.revoke(expired)
        with self.assertRaises(AuthorizationError):
            self.require("push")

        live = make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            actions=("push",),
        )
        self.assertIsNotNone(self.require("push"))
        with self.assertRaises(AuthorizationError):
            self.require("push", identity="mallory")
        self.core.authorizer.revoke(live)
        with self.assertRaises(AuthorizationError):
            self.require("push")

    def test_task_scope_cannot_be_reused_for_another_task(self) -> None:
        other_task = make_task(
            self.core, self.repository_id, stage="triaged", next_action="triage"
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            actions=("comment",),
        )
        self.assertIsNotNone(self.require("comment", task_id=self.task_id))
        with self.assertRaises(AuthorizationError):
            self.require("comment", task_id=other_task)
        with self.assertRaises(AuthorizationError):
            self.require("comment", task_id=None)

    def test_changed_repository_identity_invalidates_stale_authority(self) -> None:
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            actions=("push",),
        )
        self.assertIsNotNone(self.require("push"))
        update_repository(self.core.store, self.repository_id, github_id="9999")
        with self.assertRaises(AuthorizationError):
            self.require("push")

    def test_plan_and_fingerprint_constraints(self) -> None:
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            plan_id=self.plan_id,
            subject_fingerprint=self.fingerprint,
            actions=("create_pr",),
        )
        self.assertIsNotNone(
            self.require(
                "create_pr",
                plan_id=self.plan_id,
                subject_fingerprint=self.fingerprint,
            )
        )
        with self.assertRaises(AuthorizationError):
            self.require(
                "create_pr",
                plan_id=self.plan_id,
                subject_fingerprint="different-fingerprint",
            )
        with self.assertRaises(AuthorizationError):
            self.require("create_pr", subject_fingerprint=self.fingerprint)

    def test_target_constraint_is_exact(self) -> None:
        make_grant(
            self.core,
            self.repository_id,
            task_id=self.task_id,
            actions=("comment",),
            target={"issue": 42},
        )
        self.assertIsNotNone(self.require("comment", target={"issue": 42}))
        with self.assertRaises(AuthorizationError):
            self.require("comment", target={"issue": 43})
        with self.assertRaises(AuthorizationError):
            self.require("comment")

    def test_invalid_grants_are_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            make_grant(
                self.core,
                self.repository_id,
                task_id=self.task_id,
                actions=("teleport",),
            )
        with self.assertRaises(ValidationError):
            make_grant(
                self.core,
                self.repository_id,
                task_id=self.task_id,
                actions=("push",),
                expires_at="2020-01-01T00:00:00.000000+00:00",
            )

    def test_operations_need_task_scoped_authority_not_global_ambient_access(self) -> None:
        task_two = make_task(
            self.core, self.repository_id, stage="triaged", next_action="triage"
        )
        make_grant(
            self.core,
            self.repository_id,
            task_id=task_two,
            actions=("push",),
        )
        with self.assertRaises(AuthorizationError):
            self.require("push", task_id=self.task_id)


if __name__ == "__main__":
    unittest.main()
