"""Registered worktree ownership and workspace capture."""

from __future__ import annotations

from pathlib import Path

from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .gitops import GitState, capture_git_state
from .ids import canonical_json, new_id
from .repositories import get_repository
from .subprocess_runner import CommandRunner
from .tasks import get_task
from .util import require_text
from .workspaces import record_workspace


def register_worktree(
    store: Store,
    *,
    task_id: str,
    repository_id: str,
    path: str | Path,
    owner: str,
    base_ref: str | None = None,
    base_sha: str | None = None,
    actor: str = "engine",
) -> str:
    task = get_task(store, task_id)
    if task["repository_id"] != repository_id:
        raise ValidationError("task does not belong to the repository")
    get_repository(store, repository_id)
    normalized = str(Path(path).expanduser().resolve())
    owner = require_text(owner, "owner")
    existing = store.one(
        "SELECT * FROM worktree_registrations WHERE path = ? AND released_at IS NULL",
        (normalized,),
    )
    if existing is not None:
        if (
            existing["task_id"] == task_id
            and existing["repository_id"] == repository_id
            and existing["owner"] == owner
        ):
            return str(existing["id"])
        raise ValidationError("worktree path is already registered to another owner/task")
    registration_id = new_id("worktree")
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO worktree_registrations(id, task_id, repository_id, path,
                                               owner, base_ref, base_sha, created_at,
                                               metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                registration_id,
                task_id,
                repository_id,
                normalized,
                owner,
                base_ref,
                base_sha,
                store.now_text(),
                canonical_json({}),
            ),
        )
        record_event(
            store,
            "worktree",
            registration_id,
            "worktree.registered",
            task_id=task_id,
            payload={"path": normalized, "owner": owner},
            actor=actor,
        )
    return registration_id


def assert_worktree_owned(
    store: Store,
    *,
    task_id: str,
    repository_id: str,
    path: str | Path,
    owner: str,
) -> dict:
    normalized = str(Path(path).expanduser().resolve())
    row = store.one(
        """
        SELECT * FROM worktree_registrations
         WHERE path = ? AND task_id = ? AND repository_id = ? AND owner = ?
           AND released_at IS NULL
        """,
        (normalized, task_id, repository_id, owner),
    )
    if row is None:
        raise ValidationError(
            f"worktree is not registered to owner {owner!r} for this task: {normalized}"
        )
    return row


def release_worktree(store: Store, registration_id: str, *, actor: str = "engine") -> None:
    row = store.one(
        "SELECT * FROM worktree_registrations WHERE id = ?", (registration_id,)
    )
    if row is None:
        raise NotFoundError(f"worktree registration not found: {registration_id}")
    with store.tx(immediate=True):
        store.execute(
            "UPDATE worktree_registrations SET released_at = ? WHERE id = ? AND released_at IS NULL",
            (store.now_text(), registration_id),
        )
        record_event(
            store,
            "worktree",
            registration_id,
            "worktree.released",
            task_id=str(row["task_id"]),
            actor=actor,
        )


def latest_worktree(store: Store, task_id: str, owner: str | None = None):
    if owner is None:
        return store.one(
            "SELECT * FROM worktree_registrations WHERE task_id = ? "
            "AND released_at IS NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,),
        )
    return store.one(
        "SELECT * FROM worktree_registrations WHERE task_id = ? AND owner = ? "
        "AND released_at IS NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id, owner),
    )


def capture_owned_workspace(
    store: Store,
    runner: CommandRunner,
    *,
    task_id: str,
    repository_id: str,
    path: str | Path,
    owner: str,
    base_sha: str | None = None,
    environment=None,
) -> GitState:
    assert_worktree_owned(
        store,
        task_id=task_id,
        repository_id=repository_id,
        path=path,
        owner=owner,
    )
    state = capture_git_state(
        runner, path, base_sha=base_sha, environment=environment
    )
    if state.truncated or not state.content_complete:
        raise ValidationError(
            "workspace content cannot be captured completely; refusing to record "
            "a certified fingerprint"
        )
    record_workspace(
        store,
        task_id=task_id,
        path=state.root,
        base_sha=state.base_sha,
        head_sha=state.head_sha or "UNBORN",
        untracked_fingerprint=state.untracked_fingerprint,
        environment_fingerprint=state.environment_fingerprint,
        tracked_diff_hash=state.tracked_diff_hash,
        index_diff_hash=state.index_diff_hash,
        base_ref=state.branch,
        dirty=state.dirty,
        content_complete=state.content_complete,
        actor=owner,
    )
    return state
