"""Pull request and remote review tracking.

Recording a PR never archives the task: creation is not a terminal outcome.
"""

from __future__ import annotations

import sqlite3

from .db import Store
from .errors import ConflictError, NotFoundError, ValidationError
from .events import record_event
from .ids import new_id
from .util import require_text


def record_pull_request(
    store: Store,
    *,
    task_id: str,
    number: int,
    url: str | None = None,
    state: str = "open",
    head_sha: str | None = None,
    base_branch: str | None = None,
    draft: bool = False,
    actor: str = "engine",
) -> str:
    if number <= 0:
        raise ValidationError("pull request number must be positive")
    if state not in ("open", "closed", "merged"):
        raise ValidationError(f"invalid pull request state: {state}")
    task = store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if task is None:
        raise NotFoundError(f"task not found: {task_id}")
    pr_id = new_id("pr")
    now = store.now_text()
    try:
        with store.tx(immediate=True):
            store.execute(
                """
                INSERT INTO pull_requests(id, task_id, repository_id, number, url,
                                          state, head_sha, base_branch, draft,
                                          created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pr_id,
                    task_id,
                    task["repository_id"],
                    number,
                    url,
                    state,
                    head_sha,
                    base_branch,
                    int(bool(draft)),
                    now,
                    now,
                ),
            )
            record_event(
                store,
                "pull_request",
                pr_id,
                "pull_request.recorded",
                task_id=task_id,
                payload={"number": number, "state": state},
                actor=actor,
            )
    except sqlite3.IntegrityError as exc:
        raise ConflictError(f"pull request #{number} is already tracked") from exc
    return pr_id


def get_pull_request(store: Store, pr_id: str):
    row = store.one("SELECT * FROM pull_requests WHERE id = ?", (pr_id,))
    if row is None:
        raise NotFoundError(f"pull request not tracked: {pr_id}")
    return row


def update_pull_request_state(
    store: Store,
    pr_id: str,
    *,
    state: str,
    head_sha: str | None = None,
    draft: bool | None = None,
    actor: str = "engine",
) -> None:
    if state not in ("open", "closed", "merged"):
        raise ValidationError(f"invalid pull request state: {state}")
    row = get_pull_request(store, pr_id)
    with store.tx(immediate=True):
        store.execute(
            """
            UPDATE pull_requests
               SET state = ?, head_sha = COALESCE(?, head_sha),
                   draft = COALESCE(?, draft), updated_at = ?
             WHERE id = ?
            """,
            (
                state,
                head_sha,
                int(bool(draft)) if draft is not None else None,
                store.now_text(),
                pr_id,
            ),
        )
        record_event(
            store,
            "pull_request",
            pr_id,
            "pull_request.state_changed",
            task_id=str(row["task_id"]),
            payload={"from": row["state"], "to": state},
            actor=actor,
        )


def list_pull_requests(store: Store, task_id: str) -> list:
    return store.all(
        "SELECT * FROM pull_requests WHERE task_id = ? ORDER BY created_at, id",
        (task_id,),
    )


def record_pull_request_review(
    store: Store,
    *,
    pull_request_id: str,
    reviewer: str,
    state: str,
    commit_sha: str | None = None,
    submitted_at: str | None = None,
    actor: str = "engine",
) -> str:
    if state not in ("approved", "changes_requested", "commented", "pending"):
        raise ValidationError(f"invalid pull request review state: {state}")
    pr = get_pull_request(store, pull_request_id)
    review_id = new_id("prreview")
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO pr_reviews(id, pull_request_id, reviewer, state, commit_sha,
                                   submitted_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                review_id,
                pull_request_id,
                require_text(reviewer, "reviewer"),
                state,
                commit_sha,
                submitted_at,
                store.now_text(),
            ),
        )
        record_event(
            store,
            "pull_request",
            pull_request_id,
            "pull_request.review_recorded",
            task_id=str(pr["task_id"]),
            payload={"state": state, "reviewer": reviewer},
            actor=actor,
        )
    return review_id
