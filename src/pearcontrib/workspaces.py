"""Workspace references and checkpoint fingerprint invalidation."""

from __future__ import annotations

from dataclasses import dataclass

from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .fingerprint import CURRENT_CHECKPOINT_VERSION, workspace_fingerprint
from .ids import new_id
from .util import require_text


@dataclass(frozen=True)
class Workspace:
    id: str
    task_id: str
    path: str
    fingerprint: str
    base_sha: str
    head_sha: str
    tracked_diff_hash: str = ""
    index_diff_hash: str = ""
    checkpoint_version: int = CURRENT_CHECKPOINT_VERSION
    content_complete: bool = True


def record_workspace(
    store: Store,
    *,
    task_id: str,
    path: str,
    base_sha: str,
    head_sha: str,
    untracked_fingerprint: str,
    environment_fingerprint: str,
    tracked_diff_hash: str | None = None,
    index_diff_hash: str | None = None,
    base_ref: str | None = None,
    dirty: bool = False,
    content_complete: bool = True,
    checkpoint_version: int = CURRENT_CHECKPOINT_VERSION,
    actor: str = "engine",
) -> Workspace:
    """Persist a content-complete workspace checkpoint.

    ``tracked_diff_hash`` and ``index_diff_hash`` are required so callers cannot
    silently fall back to the old boolean-only interpretation of a dirty tree.
    """
    if store.one("SELECT 1 FROM tasks WHERE id = ?", (task_id,)) is None:
        raise NotFoundError(f"task not found: {task_id}")
    if tracked_diff_hash is None or index_diff_hash is None:
        raise ValidationError(
            "workspace checkpoints require tracked and index content hashes"
        )
    path = require_text(path, "path")
    base_sha = require_text(base_sha, "base_sha")
    head_sha = require_text(head_sha, "head_sha")
    untracked_fingerprint = require_text(
        untracked_fingerprint, "untracked_fingerprint"
    )
    environment_fingerprint = require_text(
        environment_fingerprint, "environment_fingerprint"
    )
    tracked_diff_hash = require_text(tracked_diff_hash, "tracked_diff_hash")
    index_diff_hash = require_text(index_diff_hash, "index_diff_hash")
    if int(checkpoint_version) < 1:
        raise ValidationError("checkpoint_version must be positive")
    fingerprint = workspace_fingerprint(
        base_sha,
        head_sha,
        dirty,
        untracked_fingerprint,
        environment_fingerprint,
        tracked_diff_hash,
        index_diff_hash,
        content_complete=bool(content_complete),
        checkpoint_version=int(checkpoint_version),
    )
    workspace_id = new_id("ws")
    previous = latest_workspace(store, task_id)
    now = store.now_text()
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO workspaces(id, task_id, path, base_ref, base_sha, head_sha,
                                   dirty, untracked_fingerprint,
                                   tracked_diff_hash, index_diff_hash,
                                   content_complete, checkpoint_version,
                                   environment_fingerprint, fingerprint, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workspace_id,
                task_id,
                path,
                base_ref,
                base_sha,
                head_sha,
                int(bool(dirty)),
                untracked_fingerprint,
                tracked_diff_hash,
                index_diff_hash,
                int(bool(content_complete)),
                int(checkpoint_version),
                environment_fingerprint,
                fingerprint,
                now,
            ),
        )
        previous_needs_invalidation = False
        if previous is not None:
            prev_version = int(previous["checkpoint_version"] or 1)
            previous_needs_invalidation = (
                previous["fingerprint"] != fingerprint
                or prev_version < int(checkpoint_version)
                or not bool(previous["content_complete"])
            )
        if previous_needs_invalidation:
            store.execute(
                """
                UPDATE checks SET status = 'stale',
                                  status_reason = 'working fingerprint changed'
                 WHERE task_id = ? AND status <> 'stale'
                   AND kind NOT IN ('baseline', 'benchmark_baseline')
                   AND (subject_fingerprint IS NULL OR subject_fingerprint <> ?)
                """,
                (task_id, fingerprint),
            )
            store.execute(
                """
                UPDATE evidence SET current = 0, superseded_at = ?,
                                    supersede_reason = 'working fingerprint changed'
                 WHERE task_id = ? AND current = 1
                   AND subject_fingerprint IS NOT NULL
                   AND subject_fingerprint <> ?
                """,
                (now, task_id, fingerprint),
            )
            store.execute(
                """
                UPDATE reviews SET status = 'stale'
                 WHERE task_id = ? AND status = 'current' AND subject_fingerprint <> ?
                """,
                (task_id, fingerprint),
            )
            record_event(
                store,
                "task",
                task_id,
                "task.workspace_fingerprint_changed",
                task_id=task_id,
                payload={
                    "previous": previous["fingerprint"],
                    "current": fingerprint,
                },
                actor=actor,
            )
        record_event(
            store,
            "workspace",
            workspace_id,
            "workspace.recorded",
            task_id=task_id,
            payload={
                "fingerprint": fingerprint,
                "head_sha": head_sha,
                "checkpoint_version": int(checkpoint_version),
                "content_complete": bool(content_complete),
            },
            actor=actor,
        )
    return Workspace(
        workspace_id,
        task_id,
        path,
        fingerprint,
        base_sha,
        head_sha,
        tracked_diff_hash,
        index_diff_hash,
        int(checkpoint_version),
        bool(content_complete),
    )


def latest_workspace(store: Store, task_id: str):
    return store.one(
        "SELECT * FROM workspaces WHERE task_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    )
