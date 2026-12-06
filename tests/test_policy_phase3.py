from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib.handoff import build_handoff
from pearcontrib.opencode import (
    OpenCodeAdapter,
    permission_decision,
    permission_rules,
)
from pearcontrib.service import Core
from pearcontrib.subprocess_runner import SubprocessRunner
from support import (
    FakeClock,
    make_plan,
    make_repository,
    make_task,
    make_workspace,
)


class OpenCodePolicySemanticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temporary.name) / "workspace"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _decision(self, mode, action, resource="*"):
        rules = permission_rules(mode, workspace=self.workspace)
        return permission_decision(rules, action, resource)

    def test_workspace_reads_and_edits_follow_mode(self) -> None:
        # Real V2 wire resources for internal paths are location-relative, not
        # the absolute path the caller used to name the workspace.
        for resource in (".", "README.md", "src/app.py", "src/nested/module.py"):
            with self.subTest(resource=resource):
                self.assertEqual(self._decision("investigate", "read", resource), "allow")
                self.assertEqual(self._decision("investigate", "edit", resource), "deny")
                self.assertEqual(self._decision("implement", "read", resource), "allow")
                self.assertEqual(self._decision("implement", "edit", resource), "allow")
        self.assertEqual(self._decision("investigate", "shell", "python3"), "deny")
        self.assertEqual(self._decision("implement", "shell", "python3"), "allow")

    def test_alias_and_canonical_workspace_absolute_resources_match(self) -> None:
        source = str(self.workspace / "src" / "app.py")
        canonical = str(self.workspace.resolve() / "src" / "app.py")
        for workspace in (self.workspace, self.workspace.resolve()):
            rules = permission_rules("implement", workspace=workspace)
            for resource in (source, canonical):
                with self.subTest(workspace=workspace, resource=resource):
                    self.assertEqual(
                        permission_decision(rules, "read", resource), "allow"
                    )
                    self.assertEqual(
                        permission_decision(rules, "edit", resource), "allow"
                    )

    def test_external_and_secret_paths_are_denied(self) -> None:
        self.assertEqual(self._decision("investigate", "read", "/etc/passwd"), "deny")
        external = str((Path(tempfile.gettempdir()) / "outside-workspace").resolve())
        self.assertEqual(self._decision("implement", "read", external), "deny")
        self.assertEqual(self._decision("implement", "edit", external), "deny")
        for resource in (
            ".git/config",
            "src/.git/config",
            ".env",
            "nested/.env.local",
            ".ssh/id_rsa",
            "src/credentials.json",
            "../outside",
            "src/../../outside",
        ):
            with self.subTest(resource=resource):
                self.assertEqual(self._decision("implement", "read", resource), "deny")
                self.assertEqual(self._decision("implement", "edit", resource), "deny")
        self.assertEqual(
            self._decision(
                "implement", "read", str(self.workspace / ".git" / "config")
            ),
            "deny",
        )
        self.assertEqual(
            self._decision("implement", "edit", str(self.workspace / ".env")),
            "deny",
        )
        self.assertEqual(
            self._decision(
                "implement",
                "read",
                str(Path.home() / ".config" / "opencode" / "config.json"),
            ),
            "deny",
        )
        self.assertEqual(
            self._decision("implement", "external_directory", "/tmp/outside"), "deny"
        )

    def test_dangerous_and_unknown_routes_default_to_deny(self) -> None:
        for mode in ("investigate", "implement"):
            self.assertEqual(self._decision(mode, "execute", "code"), "deny")
            self.assertEqual(self._decision(mode, "subagent", "general"), "deny")
            self.assertEqual(self._decision(mode, "github_create_issue", "*"), "deny")
            self.assertEqual(self._decision(mode, "unknown_mcp_tool", "*"), "deny")
            self.assertEqual(self._decision(mode, "totally_unknown", "*"), "deny")
            self.assertEqual(self._decision(mode, "glob", "**/*.py"), "allow")
            self.assertEqual(self._decision(mode, "grep", "secret.*"), "allow")

    def test_protected_environment_cannot_be_overridden(self) -> None:
        adapter = OpenCodeAdapter(SubprocessRunner(), executable="/bin/true")
        for key in ("PWD", "OPENCODE_CONFIG_CONTENT"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    adapter.run(
                        workspace=self.workspace,
                        message="inspect safely",
                        mode="investigate",
                        extra_env={key: "tampered"},
                    )


class HandoffAuthorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.core = Core.open(
            Path(self.temporary.name) / "state",
            clock=FakeClock(),
            recover_on_open=False,
        )
        self.repository_id = make_repository(self.core)
        self.task_id = make_task(self.core, self.repository_id)
        self.plan_id = make_plan(self.core, self.task_id)
        self.fingerprint = make_workspace(self.core, self.task_id).fingerprint

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_worker_actions_do_not_claim_broker_authority(self) -> None:
        handoff = build_handoff(
            self.core.store,
            self.task_id,
            workspace_path=str(Path(self.temporary.name) / "workspace"),
            fingerprint=self.fingerprint,
            mode="investigate",
            worker_actions=["read", "glob", "grep"],
        )
        self.assertIn("Worker actions: glob, grep, read", handoff.text)
        self.assertNotIn("Allowed broker actions", handoff.text)
        self.assertIn("Broker-gated actions", handoff.text)
        self.assertEqual(
            handoff.metadata["allowed_actions"], ["glob", "grep", "read"]
        )
        self.assertNotIn("commit", handoff.metadata["allowed_actions"])
        self.assertIn("commit", handoff.metadata["broker_gates"])


if __name__ == "__main__":
    unittest.main()
