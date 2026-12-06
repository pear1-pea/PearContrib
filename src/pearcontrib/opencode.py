"""OpenCode V2 adapter: explicit model, workspace, sessions, and JSONL events."""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .fsutil import atomic_write_text
from .ids import canonical_json
from .subprocess_runner import CommandRunner

DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"
DEFAULT_AGENT = "build"


SENSITIVE_PATH_PATTERNS = (
    # Root-level and nested forms are both listed. A simplistic fnmatch
    # evaluator does not treat "**/" as matching the empty leading path, so
    # "**/.git/**" alone would not cover a workspace-root ".git/config".
    ".git",
    ".git/*",
    ".git/**",
    "**/.git",
    "**/.git/*",
    "**/.git/**",
    ".ssh/**",
    ".ssh",
    "**/.ssh",
    "**/.ssh/**",
    ".aws/**",
    ".aws",
    "**/.aws",
    "**/.aws/**",
    ".gnupg/**",
    ".gnupg",
    "**/.gnupg",
    "**/.gnupg/**",
    ".config/opencode/**",
    ".config/opencode",
    "**/.config/opencode",
    "**/.config/opencode/**",
    ".config/gh/**",
    ".config/gh",
    "**/.config/gh",
    "**/.config/gh/**",
    ".netrc",
    ".netrc.*",
    "**/.netrc",
    "**/.netrc.*",
    ".npmrc",
    "**/.npmrc",
    ".pypirc",
    "**/.pypirc",
    "credentials",
    "credentials.*",
    "**/credentials",
    "**/credentials.*",
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "id_rsa",
    "id_rsa.*",
    "**/id_rsa",
    "**/id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "**/id_ed25519",
    "**/id_ed25519.*",
    # Path traversal is not made safe by a workspace prefix pattern.
    "*/../*",
    "*/..",
    "../*",
    "..",
    "**/../*",
    "**/..",
)

# V2 read/edit resources for paths inside the workspace are location-relative
# (for example "src/app.py" or "."). These patterns deliberately cover root
# files and nested paths; absolute external resources are denied separately.
LOCATION_RELATIVE_PATTERNS = (".", "*", "**", "**/*")


def _workspace_roots(workspace: str | Path | None) -> list[str]:
    if workspace is None:
        return []
    expanded = Path(workspace).expanduser()
    roots: list[str] = []
    for candidate in (expanded.absolute(), expanded.resolve()):
        text = str(candidate).replace("\\", "/").rstrip("/") or "/"
        if text not in roots:
            roots.append(text)
    return roots


def permission_rules(
    mode: str, workspace: str | Path | None = None
) -> list[dict[str, str]]:
    """Return the ordered V2 permission array for investigation or implementation.

    V2 evaluates rules in order and the last matching rule wins. Internal
    read/edit resources are location-relative, while external resources are
    canonical absolute paths. The array therefore starts with explicit
    default-deny, allows relative workspace reads (and edits in implement mode),
    denies absolute paths generically, then re-allows the canonical/alias
    workspace roots and finally denies sensitive and traversal paths. This keeps
    a bare "/etc/passwd" external read denied even though relative "*" is
    allowed. ``glob``/``grep`` resources are patterns/regexes, not paths, so they
    are not used for path scoping.
    """
    if mode not in ("investigate", "implement"):
        raise ValueError(f"invalid OpenCode mode: {mode}")
    roots = _workspace_roots(workspace)
    rules: list[dict[str, str]] = [
        {"action": "*", "resource": "*", "effect": "deny"},
        # Search patterns are not path scopes in V2; read/edit rules carry the
        # workspace boundary and sensitive-path exclusions.
        {"action": "glob", "resource": "*", "effect": "allow"},
        {"action": "grep", "resource": "*", "effect": "allow"},
    ]
    edit_actions = ("read", "edit") if mode == "implement" else ("read",)
    if roots:
        for action in edit_actions:
            for pattern in LOCATION_RELATIVE_PATTERNS:
                rules.append({"action": action, "resource": pattern, "effect": "allow"})
    # A relative allow above also matches an absolute string under fnmatch, so
    # external absolute resources are explicitly denied before workspace roots
    # are re-allowed.
    for action in ("read", "edit"):
        rules.append({"action": action, "resource": "/*", "effect": "deny"})
    for root in roots:
        for action in edit_actions:
            rules.append({"action": action, "resource": root, "effect": "allow"})
            rules.append({"action": action, "resource": f"{root}/**", "effect": "allow"})
    if mode == "implement":
        rules.append({"action": "shell", "resource": "*", "effect": "allow"})
    else:
        rules.append({"action": "edit", "resource": "*", "effect": "deny"})
        rules.append({"action": "shell", "resource": "*", "effect": "deny"})
    sensitive_patterns: list[str] = list(SENSITIVE_PATH_PATTERNS)
    for root in roots:
        for pattern in SENSITIVE_PATH_PATTERNS:
            sensitive_patterns.append(f"{root}/{pattern}")
    for pattern in dict.fromkeys(sensitive_patterns):
        rules.append({"action": "read", "resource": pattern, "effect": "deny"})
        rules.append({"action": "edit", "resource": pattern, "effect": "deny"})
    for action in ("subagent", "execute", "external_directory"):
        rules.append({"action": action, "resource": "*", "effect": "deny"})
    return rules


def permission_decision(
    rules: Sequence[Mapping[str, str]], action: str, resource: str = "*"
) -> str:
    """Evaluate ordered V2 rules (last match wins) for tests and diagnostics."""
    decision = "deny"
    resource = str(resource).replace("\\", "/")
    if resource.startswith("/"):
        try:
            # Diagnostics use the canonical form for absolute resources, just
            # as V2 does for external paths. This also makes workspace symlink
            # aliases compare consistently with the canonical PWD.
            resource = str(Path(resource).resolve()).replace("\\", "/")
        except OSError:
            pass
    for rule in rules:
        rule_action = str(rule.get("action", ""))
        if rule_action not in ("*", action):
            continue
        pattern = str(rule.get("resource", "*")).replace("\\", "/")
        if pattern != "*" and pattern != resource:
            if not fnmatch.fnmatchcase(resource, pattern):
                continue
        decision = str(rule.get("effect", "deny"))
    return decision


def config_content(
    mode: str, agent: str = DEFAULT_AGENT, workspace: str | Path | None = None
) -> str:
    """Build the per-process V2 config; the user's global config is untouched."""
    rules = permission_rules(mode, workspace)
    return canonical_json(
        {
            "permissions": rules,
            "agents": {agent: {"permissions": rules}},
        }
    )


def build_command(
    *,
    message: str,
    model: str,
    agent: str = DEFAULT_AGENT,
    session_id: str | None = None,
    executable: str = "opencode",
    isolation_argv: Sequence[str] | None = None,
) -> list[str]:
    if not model.strip():
        raise ValueError("OpenCode model must be non-empty")
    if not message.strip():
        raise ValueError("OpenCode message must be non-empty")
    command = [
        executable,
        "run",
        "--model",
        model,
        "--format",
        "json",
        "--standalone",
        "--agent",
        agent,
    ]
    if session_id:
        command.extend(["--session", session_id])
    command.append(message)
    if isolation_argv:
        command = [str(part) for part in isolation_argv] + command
    return command


@dataclass(frozen=True)
class OpenCodeEvent:
    type: str
    session_id: str | None
    part_type: str | None = None
    text: str | None = None
    error: dict[str, Any] | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedEvents:
    events: list[OpenCodeEvent] = field(default_factory=list)
    unknown: list[dict[str, Any]] = field(default_factory=list)
    malformed_lines: list[str] = field(default_factory=list)
    text_parts: list[str] = field(default_factory=list)
    session_ids: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def session_id(self) -> str | None:
        unique = list(dict.fromkeys(self.session_ids))
        return unique[0] if len(unique) == 1 else None

    @property
    def session_conflict(self) -> bool:
        return len(set(self.session_ids)) > 1


def parse_events(stdout: str) -> ParsedEvents:
    parsed = ParsedEvents()
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            parsed.malformed_lines.append(line[:500])
            continue
        if not isinstance(payload, dict):
            parsed.malformed_lines.append(line[:500])
            continue
        event_type = payload.get("type")
        if not isinstance(event_type, str):
            parsed.malformed_lines.append(line[:500])
            continue
        session_id = payload.get("sessionID")
        if session_id is not None and not isinstance(session_id, str):
            parsed.malformed_lines.append(line[:500])
            continue
        if session_id:
            parsed.session_ids.append(session_id)
        part = payload.get("part") if isinstance(payload.get("part"), dict) else {}
        event = OpenCodeEvent(
            type=event_type,
            session_id=session_id,
            part_type=part.get("type") if isinstance(part.get("type"), str) else None,
            text=part.get("text") if isinstance(part.get("text"), str) else None,
            error=payload.get("error") if isinstance(payload.get("error"), dict) else None,
            raw=payload,
        )
        parsed.events.append(event)
        if event_type == "text":
            if event.text:
                parsed.text_parts.append(event.text)
        elif event_type == "error":
            parsed.errors.append(event.error or {"type": "unknown"})
        elif event_type == "step_start":
            pass
        else:
            parsed.unknown.append(payload)
    return parsed


def classify_error(error: dict[str, Any]) -> str:
    kind = str(error.get("type") or "").lower()
    status = error.get("status")
    if "quota" in kind or status == 402:
        return "provider_quota"
    if "auth" in kind or status in (401, 403):
        return "provider_auth"
    return "provider_error"


@dataclass
class OpenCodeResult:
    command: tuple[str, ...]
    workspace: str
    model: str
    exit_code: int
    timed_out: bool
    cancelled: bool
    descendants_stopped: bool
    parsed: ParsedEvents
    session_id: str | None
    meaningful: bool
    failure_kind: str | None
    stdout: str
    stderr: str
    log_path: str | None = None
    log_artifact_id: str | None = None

    @property
    def completed(self) -> bool:
        return self.failure_kind is None and self.meaningful


class OpenCodeAdapter:
    def __init__(
        self,
        runner: CommandRunner,
        *,
        executable: str = "opencode",
        model: str = DEFAULT_MODEL,
        agent: str = DEFAULT_AGENT,
        artifacts=None,
    ) -> None:
        self.runner = runner
        self.executable = executable
        self.model = model
        self.agent = agent
        self.artifacts = artifacts

    def run(
        self,
        *,
        workspace: str | Path,
        message: str,
        mode: str = "implement",
        session_id: str | None = None,
        timeout: float = 1800.0,
        isolation_argv: Sequence[str] | None = None,
        cancel_event=None,
        on_start=None,
        log_path: str | Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> OpenCodeResult:
        workspace_path = str(Path(workspace).expanduser().resolve())
        command = build_command(
            message=message,
            model=self.model,
            agent=self.agent,
            session_id=session_id,
            executable=self.executable,
            isolation_argv=isolation_argv,
        )
        env = {
            "PWD": workspace_path,
            "OPENCODE_CONFIG_CONTENT": config_content(
                mode, self.agent, workspace=workspace_path
            ),
        }
        if extra_env:
            protected = {"PWD", "OPENCODE_CONFIG_CONTENT"}
            overridden = sorted(protected.intersection(str(key) for key in extra_env))
            if overridden:
                raise ValueError(
                    "extra_env cannot override canonical OpenCode environment: "
                    + ", ".join(overridden)
                )
            env.update({str(key): str(value) for key, value in extra_env.items()})
        kwargs: dict[str, Any] = {}
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        if on_start is not None:
            kwargs["on_start"] = on_start
        try:
            result = self.runner.run(
                command,
                cwd=workspace_path,
                timeout=timeout,
                env=env,
                **kwargs,
            )
        except TypeError as exc:
            # Keep the adapter usable with older injected runners while the
            # real runner supports process-start receipts.
            message = str(exc)
            if kwargs.get("on_start") is not None and "on_start" in message:
                kwargs.pop("on_start")
                result = self.runner.run(
                    command,
                    cwd=workspace_path,
                    timeout=timeout,
                    env=env,
                    **kwargs,
                )
            else:
                raise
        parsed = parse_events(result.stdout)
        failure_kind = None
        if result.cancelled:
            failure_kind = "cancelled"
        elif result.timed_out:
            failure_kind = "timeout"
        elif not getattr(result, "descendants_stopped", True):
            failure_kind = "descendants_unconfirmed"
        elif getattr(result, "truncated", False):
            failure_kind = "truncated_output"
        elif parsed.malformed_lines:
            failure_kind = "malformed_event"
        elif parsed.session_conflict:
            failure_kind = "session_conflict"
        elif parsed.errors:
            failure_kind = classify_error(parsed.errors[0])
        elif result.returncode != 0:
            failure_kind = "nonzero_exit"
        elif not parsed.session_id:
            failure_kind = "missing_session"
        elif not parsed.text_parts:
            failure_kind = "no_meaningful_output"
        resolved_log = None
        artifact_id = None
        if log_path is not None:
            resolved_log = str(Path(log_path).expanduser())
            atomic_write_text(Path(resolved_log), result.stdout)
        if self.artifacts is not None:
            artifact_id = self.artifacts.put_bytes(
                result.stdout.encode("utf-8"),
                media_type="application/x-ndjson",
                original_name="opencode-events.jsonl",
            )
        return OpenCodeResult(
            command=tuple(command),
            workspace=workspace_path,
            model=self.model,
            exit_code=result.returncode,
            timed_out=result.timed_out,
            cancelled=result.cancelled,
            descendants_stopped=getattr(result, "descendants_stopped", True),
            parsed=parsed,
            session_id=parsed.session_id,
            meaningful=bool(parsed.text_parts)
            and bool(parsed.session_id)
            and not parsed.malformed_lines
            and not parsed.errors,
            failure_kind=failure_kind,
            stdout=result.stdout,
            stderr=result.stderr,
            log_path=resolved_log,
            log_artifact_id=artifact_id,
        )
