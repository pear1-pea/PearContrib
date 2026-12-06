"""Read-only PR/CI sync and explicit review-item tracking."""

from __future__ import annotations

from . import leases, snapshots
from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .github import GhClient, GithubError
from .ids import new_id
from .lifecycle import upsert_github_repository
from .pull_requests import update_pull_request_state
from .repositories import get_repository
from .tasks import archive_task, get_task, update_task
from .util import require_text

CI_GREEN = {"success", "neutral", "skipped"}
CI_FAIL = {"failure", "timed_out", "action_required", "startup_failure"}
CI_CANCEL = {"cancelled"}
CI_BLOCK = {"blocked"}


def aggregate_ci(state: dict) -> dict:
    """Never call missing CI green."""
    runs = state.get("check_runs", [])
    statuses = state.get("statuses", [])
    if not runs and not statuses:
        return {
            "state": "absent",
            "green": False,
            "known": False,
            "reason": "no check runs or commit statuses reported",
        }
    if not state.get("complete", False):
        return {
            "state": "unknown",
            "green": False,
            "known": False,
            "reason": state.get("unknown_reason") or "check pagination incomplete",
        }
    pending = []
    failing = []
    cancelled = []
    blocked = []
    for run in runs:
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status in ("queued", "in_progress", "requested", "waiting", "pending"):
            pending.append(
                {"name": run.get("name") or run.get("id"), "status": status}
            )
        elif conclusion in CI_FAIL:
            failing.append(run.get("name") or run.get("id"))
        elif conclusion in CI_CANCEL:
            cancelled.append(run.get("name") or run.get("id"))
        elif conclusion in CI_BLOCK:
            blocked.append(run.get("name") or run.get("id"))
    for status in statuses:
        value = str(status.get("state") or "").lower()
        if value == "pending":
            pending.append({"name": status.get("context"), "status": "pending"})
        elif value in ("failure", "error"):
            failing.append(status.get("context"))
        elif value in CI_BLOCK:
            blocked.append(status.get("context"))
    if pending:
        statuses_seen = {item["status"] for item in pending}
        state = (
            "running"
            if "in_progress" in statuses_seen
            else "queued"
            if statuses_seen & {"queued", "requested", "waiting"}
            else "pending"
        )
        return {
            "state": state,
            "green": False,
            "known": True,
            "pending": pending,
        }
    if failing:
        return {"state": "failing", "green": False, "known": True, "failing": failing}
    if cancelled:
        return {"state": "cancelled", "green": False, "known": True, "cancelled": cancelled}
    if blocked:
        return {"state": "blocked", "green": False, "known": True, "blocked": blocked}
    conclusions = [
        str(run.get("conclusion") or "").lower() for run in runs if run.get("conclusion")
    ] + [str(status.get("state") or "").lower() for status in statuses]
    if conclusions and all(value in CI_GREEN for value in conclusions):
        return {"state": "passing", "green": True, "known": True, "pending": []}
    return {
        "state": "unknown",
        "green": False,
        "known": False,
        "reason": "one or more check states were not recognized",
    }


def _pr_row(store: Store, task_id: str, number: int | None):
    if number is not None:
        return store.one(
            "SELECT * FROM pull_requests WHERE task_id = ? AND number = ?",
            (task_id, number),
        )
    return store.one(
        "SELECT * FROM pull_requests WHERE task_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id,),
    )


def _invalidate_for_new_head(store: Store, task_id: str, head_sha: str, actor: str) -> None:
    with store.tx(immediate=True):
        store.execute(
            "UPDATE checks SET status = 'stale', status_reason = 'remote PR head changed' "
            "WHERE task_id = ? AND status IN ('passed','failed','running')",
            (task_id,),
        )
        store.execute(
            "UPDATE reviews SET status = 'stale' WHERE task_id = ? AND status = 'current'",
            (task_id,),
        )
        record_event(
            store,
            "task",
            task_id,
            "task.remote_head_changed",
            task_id=task_id,
            payload={"head_sha": head_sha},
            actor=actor,
        )


def _release_terminal_leases(store: Store, task_id: str, actor: str) -> None:
    leases.release_task_work_leases(store, task_id, actor=actor)


def upsert_review_item(
    store: Store,
    *,
    task_id: str,
    pull_request_id: str | None,
    source_kind: str,
    source_id: str,
    statement: str,
    path: str | None = None,
    line: int | None = None,
    code_sha: str | None = None,
    state: str = "open",
    actor: str = "engine",
) -> str:
    if state not in ("open", "code_addressed", "reply_pending", "upstream_resolved"):
        raise ValidationError(f"invalid review item state: {state}")
    existing = store.one(
        "SELECT * FROM review_items WHERE task_id = ? AND source_kind = ? AND source_id = ?",
        (task_id, source_kind, source_id),
    )
    now = store.now_text()
    if existing:
        with store.tx(immediate=True):
            store.execute(
                """
                UPDATE review_items
                   SET statement = ?, path = ?, line = ?, code_sha = ?, updated_at = ?
                 WHERE id = ?
                """,
                (
                    require_text(statement, "statement"),
                    path,
                    line,
                    code_sha,
                    now,
                    existing["id"],
                ),
            )
        return str(existing["id"])
    item_id = new_id("reviewitem")
    with store.tx(immediate=True):
        store.execute(
            """
            INSERT INTO review_items(id, task_id, pull_request_id, source_kind,
                                     source_id, path, line, code_sha, state,
                                     statement, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                task_id,
                pull_request_id,
                source_kind,
                source_id,
                path,
                line,
                code_sha,
                state,
                require_text(statement, "statement"),
                now,
                now,
            ),
        )
        record_event(
            store,
            "review_item",
            item_id,
            "review_item.recorded",
            task_id=task_id,
            payload={"state": state, "source": source_kind},
            actor=actor,
        )
    return item_id


def mark_review_item(
    store: Store, item_id: str, *, state: str, actor: str = "engine"
) -> None:
    if state not in ("open", "code_addressed", "reply_pending", "upstream_resolved"):
        raise ValidationError(f"invalid review item state: {state}")
    row = store.one("SELECT * FROM review_items WHERE id = ?", (item_id,))
    if row is None:
        raise NotFoundError(f"review item not found: {item_id}")
    with store.tx(immediate=True):
        store.execute(
            "UPDATE review_items SET state = ?, updated_at = ? WHERE id = ?",
            (state, store.now_text(), item_id),
        )
        record_event(
            store,
            "review_item",
            item_id,
            "review_item.state_changed",
            task_id=str(row["task_id"]),
            payload={"from": row["state"], "to": state},
            actor=actor,
        )


def sync_task(
    store: Store,
    gh: GhClient,
    *,
    task_id: str,
    monitor_owner: str,
    pr_number: int | None = None,
    dry_run: bool = False,
    actor: str = "engine",
) -> dict:
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    if not dry_run:
        try:
            upsert_github_repository(
                store, gh, str(repository["owner"]), str(repository["name"])
            )
        except GithubError:
            # A transient metadata failure must not turn a read-only sync into a
            # guessed write. Continue with stored coordinates; pagination/receipts
            # remain explicit.
            pass
        repository = get_repository(store, str(task["repository_id"]))
    row = _pr_row(store, task_id, pr_number)
    if row is None:
        raise ValidationError(
            "no tracked pull request for this task; publish one or pass --pr"
        )
    number = int(row["number"])
    scope = f"pr:{repository['id']}:{number}"
    if not dry_run:
        snapshots.claim_monitor(
            store, scope=scope, owner=require_text(monitor_owner, "monitor_owner"), ttl_seconds=300
        )
    state = gh.pr_state(str(repository["owner"]), str(repository["name"]), number)
    ci = aggregate_ci(state)
    head_sha = state.get("head_sha")
    old_head = row["head_sha"]
    pr_payload = state.get("pull_request") or {}
    review_blocked = bool(
        pr_payload.get("mergeable_state") == "blocked"
        or any(
            str(review.get("state") or "").upper() == "CHANGES_REQUESTED"
            for review in state.get("reviews", [])
        )
    )
    if not dry_run and head_sha and old_head and head_sha != old_head:
        _invalidate_for_new_head(store, task_id, str(head_sha), actor)
    snapshot_id = None
    if not dry_run:
        snapshot_id = snapshots.record_snapshot(
            store,
            repository_id=str(repository["id"]),
            task_id=task_id,
            kind="pr_state",
            source_ref=str(number),
            payload=state,
            complete=bool(state.get("complete")),
            page_count=sum(
                int(page.get("page_count", 0)) for page in state.get("pages", {}).values()
            ),
            item_count=len(state.get("comments", []))
            + len(state.get("reviews", []))
            + len(state.get("review_comments", []))
            + len(state.get("check_runs", []))
            + len(state.get("statuses", [])),
            truncated=not bool(state.get("complete")),
            unknown_reason=state.get("unknown_reason"),
            metadata={"ci_state": ci, "head_sha": head_sha, "review_blocked": review_blocked},
            actor=actor,
        )
        pr = state.get("pull_request") or {}
        pr_state = "merged" if pr.get("merged_at") else str(pr.get("state") or row["state"])
        if pr_state not in ("open", "closed", "merged"):
            pr_state = str(row["state"])
        update_pull_request_state(
            store, str(row["id"]), state=pr_state, head_sha=head_sha,
            draft=pr.get("draft", pr.get("isDraft")) if isinstance(pr, dict) else None,
            actor=actor,
        )
        for review_comment in state.get("review_comments", []):
            upsert_review_item(
                store,
                task_id=task_id,
                pull_request_id=str(row["id"]),
                source_kind="review_comment",
                source_id=str(review_comment.get("id")),
                statement=str(review_comment.get("body") or "")[:4000],
                path=review_comment.get("path"),
                line=review_comment.get("line") or review_comment.get("original_line"),
                code_sha=review_comment.get("commit_id"),
                actor=actor,
            )
        if pr_state == "merged" and task["stage"] != "archived":
            archive_task(store, task_id, outcome="merged", actor=actor)
            _release_terminal_leases(store, task_id, actor)
        elif pr_state == "closed" and task["stage"] != "archived":
            archive_task(store, task_id, outcome="closed_unmerged", actor=actor)
            _release_terminal_leases(store, task_id, actor)
        elif pr_state == "open" and task["stage"] not in ("archived",):
            pending_review = bool(state.get("requested_reviewers")) or bool(
                state.get("requested_teams")
            )
            next_action = (
                "address requested review"
                if pending_review
                else "wait for CI/review; sync on demand"
            )
            update_task(store, task_id, next_action=next_action, actor=actor)
    return {
        "task_id": task_id,
        "pr_number": number,
        "pr_state": (state.get("pull_request") or {}).get("state"),
        "merged": bool((state.get("pull_request") or {}).get("merged_at")),
        "head_sha": head_sha,
        "old_head_sha": old_head,
        "head_changed": bool(head_sha and old_head and head_sha != old_head),
        "ci": ci,
        "review_blocked": review_blocked,
        "requested_reviewers": state.get("requested_reviewers", []),
        "requested_teams": state.get("requested_teams", []),
        "review_items": store.all(
            "SELECT * FROM review_items WHERE task_id = ? ORDER BY created_at", (task_id,)
        ),
        "complete": bool(state.get("complete")),
        "unknown_reason": state.get("unknown_reason"),
        "snapshot_id": snapshot_id,
        "monitor": snapshots.monitor_status(store, scope),
        "dry_run": dry_run,
    }
