from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from pearcontrib.opencode import (
    DEFAULT_MODEL,
    OpenCodeAdapter,
    config_content,
    parse_events,
    permission_rules,
)
from pearcontrib.subprocess_runner import SubprocessRunner

FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time
receipt = os.environ.get("FAKE_RECEIPT")
if receipt:
    pathlib.Path(receipt).write_text(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "pwd": os.environ.get("PWD"),
        "config": os.environ.get("OPENCODE_CONFIG_CONTENT"),
        "permission_env": os.environ.get("OPENCODE_PERMISSION"),
    }), encoding="utf-8")
mode = os.environ.get("FAKE_MODE", "ok")
sid = os.environ.get("FAKE_SESSION", "session-1")
print(json.dumps({"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}}))
if mode == "quota":
    print(json.dumps({"type": "error", "sessionID": sid, "error": {"type": "provider.quota", "message": "quota", "status": 402}}))
    sys.exit(0)
if mode == "v2_final":
    print(json.dumps({"type": "tool_use", "sessionID": sid, "part": {"type": "tool_use", "tool": "read"}}))
    print(json.dumps({"type": "step_finish", "sessionID": sid, "part": {"type": "step-finish", "reason": "tool-calls"}}))
    print(json.dumps({"type": "text", "sessionID": sid, "part": {"type": "text", "text": "final answer"}}))
    sys.exit(0)
if mode == "deny_all":
    sys.exit(0)
if mode == "malformed":
    print("{not-json")
    sys.exit(0)
if mode == "fail":
    sys.exit(2)
if mode == "timeout":
    time.sleep(5)
    sys.exit(0)
print(json.dumps({"type": "text", "sessionID": sid, "part": {"type": "text", "text": "worker completed"}}))
print(json.dumps({"type": "future_event", "sessionID": sid, "future": {"kept": True}}))
'''


class OpenCodeAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.receipt = self.base / "receipt.json"
        self.executable = self.base / "fake-opencode"
        self.executable.write_text(FAKE, encoding="utf-8")
        self.executable.chmod(
            self.executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        self.adapter = OpenCodeAdapter(
            SubprocessRunner(), executable=str(self.executable), artifacts=None
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _run(self, mode="ok", session=None):
        os.environ.pop("OPENCODE_PERMISSION", None)
        return self.adapter.run(
            workspace=self.workspace,
            message="inspect safely",
            mode="investigate",
            session_id=session,
            timeout=2.0,
            extra_env={"FAKE_MODE": mode, "FAKE_RECEIPT": str(self.receipt)},
        )

    def test_default_model_session_cwd_pwd_and_v2_config(self) -> None:
        self.assertEqual(DEFAULT_MODEL, "opencode-go/deepseek-v4.1-flash")
        result = self._run(session="saved-session")
        self.assertTrue(result.completed, result.failure_kind)
        receipt = json.loads(self.receipt.read_text(encoding="utf-8"))
        self.assertIn("--standalone", receipt["argv"])
        self.assertIn("--format", receipt["argv"])
        self.assertEqual(receipt["argv"][receipt["argv"].index("--model") + 1], DEFAULT_MODEL)
        self.assertEqual(
            receipt["argv"][receipt["argv"].index("--session") + 1], "saved-session"
        )
        self.assertNotIn("--auto", receipt["argv"])
        self.assertEqual(Path(receipt["cwd"]).resolve(), self.workspace.resolve())
        self.assertEqual(Path(receipt["pwd"]).resolve(), self.workspace.resolve())
        self.assertIsNone(receipt["permission_env"])
        config = json.loads(receipt["config"])
        self.assertIsInstance(config["permissions"], list)
        self.assertIn("build", config["agents"])
        actions = {(rule["action"], rule["effect"]) for rule in config["permissions"]}
        self.assertIn(("shell", "deny"), actions)
        self.assertIn(("edit", "deny"), actions)
        self.assertIn(("subagent", "deny"), actions)
        self.assertIn(("read", "allow"), actions)
        self.assertIn("future_event", [event.type for event in result.parsed.events])
        self.assertFalse(result.parsed.malformed_lines)
        self.assertEqual(result.session_id, "session-1")

    def test_v2_final_text_without_terminal_step_finish_is_review_return(self) -> None:
        # Real successful V2 runs can end with a final assistant text record
        # and no terminal step_finish. Completion remains a return-for-review
        # signal, not certification of contribution checks.
        result = self._run("v2_final")
        self.assertTrue(result.completed, result.failure_kind)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.session_id, "session-1")
        self.assertTrue(result.parsed.text_parts)
        self.assertFalse(
            any(
                event.type == "step_finish"
                and event.raw.get("part", {}).get("reason") == "stop"
                for event in result.parsed.events
            )
        )

    def test_api_error_exit_zero_is_not_success(self) -> None:
        result = self._run("quota")
        self.assertFalse(result.completed)
        self.assertEqual(result.failure_kind, "provider_quota")
        self.assertEqual(result.exit_code, 0)

    def test_deny_all_exit_zero_has_no_meaningful_completion(self) -> None:
        result = self._run("deny_all")
        self.assertFalse(result.completed)
        self.assertEqual(result.failure_kind, "no_meaningful_output")

    def test_malformed_and_nonzero_are_failures(self) -> None:
        malformed = self._run("malformed")
        self.assertFalse(malformed.completed)
        self.assertEqual(malformed.failure_kind, "malformed_event")
        failed = self._run("fail")
        self.assertFalse(failed.completed)
        self.assertEqual(failed.failure_kind, "nonzero_exit")

    def test_timeout_is_honest(self) -> None:
        result = self._run("timeout")
        self.assertFalse(result.completed)
        self.assertEqual(result.failure_kind, "timeout")
        self.assertTrue(result.timed_out)

    def test_permission_modes_are_ordered_and_deny_subagents(self) -> None:
        investigate = permission_rules("investigate")
        implement = permission_rules("implement")
        self.assertTrue(all(rule["effect"] == "deny" for rule in investigate if rule["action"] == "shell"))
        self.assertTrue(any(rule["effect"] == "allow" for rule in implement if rule["action"] == "shell"))
        self.assertTrue(all(rule["effect"] == "deny" for rule in implement if rule["action"] == "subagent"))
        self.assertEqual(json.loads(config_content("implement"))["agents"]["build"]["permissions"], implement)

    def test_parser_rejects_malformed_and_tracks_unknown(self) -> None:
        parsed = parse_events(
            '{"type":"step_start","sessionID":"s","part":{"type":"step-start"}}\n'
            '{"type":"future","sessionID":"s","x":1}\n'
            'not json\n'
        )
        self.assertEqual(parsed.unknown[0]["type"], "future")
        self.assertEqual(len(parsed.malformed_lines), 1)


if __name__ == "__main__":
    unittest.main()
