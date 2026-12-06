"""Stable fingerprints for repositories and working checkpoints."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .ids import checkpoint_fingerprint

# Version 2 checkpoints hash tracked index/worktree content. Version 1 rows were
# written before that content existed and can never be treated as certified.
CURRENT_CHECKPOINT_VERSION = 2


def workspace_fingerprint(
    base_sha: str,
    head_sha: str,
    dirty: bool,
    untracked_fingerprint: str,
    environment_fingerprint: str,
    tracked_diff_hash: str = "",
    index_diff_hash: str = "",
    *,
    content_complete: bool = True,
    checkpoint_version: int = CURRENT_CHECKPOINT_VERSION,
) -> str:
    """Hash the inputs that make a command result applicable.

    Tracked worktree content, staged/index content, untracked content, the base
    and head commits, and the tool environment all participate. A dirty boolean
    is retained for readability but is never the only description of a change.
    """
    return checkpoint_fingerprint(
        {
            "base_sha": base_sha,
            "head_sha": head_sha,
            "dirty": bool(dirty),
            "tracked_diff": tracked_diff_hash,
            "index_diff": index_diff_hash,
            "untracked": untracked_fingerprint,
            "environment": environment_fingerprint,
            "content_complete": bool(content_complete),
            "checkpoint_version": int(checkpoint_version),
        }
    )


def check_definition_fingerprint(
    *,
    definition_id: str | None,
    name: str,
    kind: str,
    command: Sequence[str],
    cwd: str | None,
    timeout_seconds: int,
    environment_overrides: Mapping[str, str] | None,
    expected: str,
    required: bool,
) -> str:
    """Hash the execution contract of a configured check.

    Environment values are represented by a digest plus their key names so the
    fingerprint can be compared in logs and reports without leaking secrets.
    """
    from .subprocess_runner import environment_override_fingerprint

    overrides = {
        str(key): str(value)
        for key, value in dict(environment_overrides or {}).items()
    }
    return checkpoint_fingerprint(
        {
            "definition_id": definition_id or "",
            "name": name,
            "kind": kind,
            "command": list(command or []),
            "cwd": str(cwd) if cwd else "",
            "timeout_seconds": int(timeout_seconds),
            "environment_override_fingerprint": environment_override_fingerprint(
                overrides
            ),
            "environment_override_keys": sorted(overrides),
            "expected": expected,
            "required": bool(required),
        }
    )


def check_row_fingerprint(row: Any) -> str:
    """Compute the current execution fingerprint of a stored check definition."""
    import json

    try:
        command = json.loads(row["command_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        command = []
    try:
        environment = json.loads(row["environment_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        environment = {}
    return check_definition_fingerprint(
        definition_id=str(row["id"]),
        name=str(row["name"]),
        kind=str(row["kind"]),
        command=command,
        cwd=row["cwd"],
        timeout_seconds=int(row["timeout_seconds"]),
        environment_overrides=environment,
        expected=str(row["expected"]),
        required=bool(row["required"]),
    )


def repository_fingerprint(
    provider: str,
    github_id: str | None,
    owner: str,
    name: str,
) -> str:
    """Hash a repository's provider identity and coordinate."""
    return checkpoint_fingerprint(
        {
            "provider": provider,
            "github_id": github_id or "",
            "owner": owner,
            "name": name,
        }
    )
