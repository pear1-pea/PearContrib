"""Delete local checkouts of repositories that have stopped progressing.

A repository is stale when no durable activity has been recorded for it within
the configured window. Only paths that were registered as workspaces or
contribution destinations are considered. A directory is removed only when it
is a clean checkout whose HEAD is already contained in a remote-tracking
branch; everything else is reported and left untouched.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path

from . import gitops
from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .ids import format_time, parse_time
from .subprocess_runner import CommandRunner

DEFAULT_STALE_DAYS = 14
_ACTIVE_STATUSES = ("queued", "running")


def prune_repositories(
    store: Store,
    runner: CommandRunner,
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    apply: bool = False,
    repository_ids: list[str] | None = None,
    actor: str = "engine",
) -> dict:
    """Report or delete local checkouts of repositories with no recent activity."""
    if int(stale_days) < 1:
        raise ValidationError("stale_days must be at least 1")
    now = store.now()
    if repository_ids:
        repositories = []
        for repository_id in repository_ids:
            row = store.one("SELECT * FROM repositories WHERE id = ?", (repository_id,))
            if row is None:
                raise NotFoundError(f"repository not found: {repository_id}")
            repositories.append(row)
    else:
        repositories = store.all("SELECT * FROM repositories ORDER BY owner, name")

    report: dict = {
        "dry_run": not apply,
        "stale_days": int(stale_days),
        "checked_at": format_time(now),
        "repositories": [],
        "deleted": [],
        "would_delete": [],
        "skipped": [],
    }
    for repository in repositories:
        report["repositories"].append(
            _prune_repository(
                store,
                runner,
                repository,
                now=now,
                stale_days=int(stale_days),
                apply=apply,
                actor=actor,
                report=report,
            )
        )
    return report


def _prune_repository(
    store: Store,
    runner: CommandRunner,
    repository,
    *,
    now: datetime,
    stale_days: int,
    apply: bool,
    actor: str,
    report: dict,
) -> dict:
    repository_id = str(repository["id"])
    last_activity = _last_activity(store, repository_id)
    stale = now - last_activity >= timedelta(days=stale_days)
    entry = {
        "repository_id": repository_id,
        "repository": f"{repository['owner']}/{repository['name']}",
        "last_activity": format_time(last_activity),
        "stale": stale,
        "paths": [],
    }
    if not stale:
        return entry

    paths = _registered_paths(store, repository_id)
    active_task = _active_task_id(store, repository_id)
    if active_task is not None:
        reason = f"task {active_task} is queued or running"
        for path, registration_ids, _active_ids in paths:
            entry["paths"].append(
                {
                    "path": path,
                    "action": "skip",
                    "reason": reason,
                    "registration_ids": list(registration_ids),
                }
            )
            report["skipped"].append({"path": path, "reason": reason})
        return entry

    for path, registration_ids, active_ids in paths:
        outcome = _check_path(
            store, runner, repository_id, path, state_root=store.path.parent
        )
        if outcome["action"] == "missing" and not active_ids:
            # A released registration whose directory is already gone.
            continue
        item = {
            "path": path,
            "action": outcome["action"],
            "reason": outcome["reason"],
            "registration_ids": list(registration_ids),
        }
        if outcome["action"] == "delete":
            if apply:
                error = _delete_checkout(
                    store,
                    runner,
                    path,
                    registration_ids,
                    repository_id=repository_id,
                    actor=actor,
                )
                if error is not None:
                    item["action"] = "skip"
                    item["reason"] = error
                else:
                    item["action"] = "deleted"
                    report["deleted"].append(path)
            else:
                item["action"] = "would_delete"
                report["would_delete"].append(path)
        if item["action"] in ("skip", "missing"):
            report["skipped"].append({"path": path, "reason": item["reason"]})
        entry["paths"].append(item)

    deleted = [
        item["path"] for item in entry["paths"] if item["action"] == "deleted"
    ]
    if apply and deleted:
        record_event(
            store,
            "repository",
            repository_id,
            "repository.pruned",
            payload={"paths": deleted, "stale_days": stale_days},
            actor=actor,
        )
    return entry


def _last_activity(store: Store, repository_id: str) -> datetime:
    row = store.one(
        """
        SELECT MAX(ts) AS ts FROM (
            SELECT MAX(updated_at) AS ts FROM tasks WHERE repository_id = ?
            UNION ALL
            SELECT MAX(created_at) FROM worktree_registrations WHERE repository_id = ?
            UNION ALL
            SELECT MAX(w.created_at) FROM workspaces w
                JOIN tasks t ON t.id = w.task_id WHERE t.repository_id = ?
            UNION ALL
            SELECT MAX(e.created_at) FROM events e
                JOIN tasks t ON t.id = e.task_id WHERE t.repository_id = ?
            UNION ALL
            SELECT MAX(e.created_at) FROM events e
                WHERE e.entity_type = 'repository' AND e.entity_id = ?
        )
        """,
        (repository_id, repository_id, repository_id, repository_id, repository_id),
    )
    if row is not None and row["ts"]:
        return parse_time(str(row["ts"]))
    repository = store.one(
        "SELECT updated_at FROM repositories WHERE id = ?", (repository_id,)
    )
    if repository is not None:
        return parse_time(str(repository["updated_at"]))
    return store.now()


def _active_task_id(store: Store, repository_id: str) -> str | None:
    placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
    row = store.one(
        f"SELECT id FROM tasks WHERE repository_id = ? "
        f"AND execution_status IN ({placeholders}) LIMIT 1",
        (repository_id, *_ACTIVE_STATUSES),
    )
    if row is not None:
        return str(row["id"])
    lease = store.one(
        "SELECT t.id FROM resource_leases l "
        "JOIN tasks t ON l.resource = 'task:' || t.id "
        "WHERE t.repository_id = ? AND l.status = 'active' LIMIT 1",
        (repository_id,),
    )
    return None if lease is None else str(lease["id"])


def _registered_paths(
    store: Store, repository_id: str
) -> list[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    """Return each registered path with all and still-active registration ids."""
    paths: dict[str, list[tuple[str, bool]]] = {}
    for row in store.all(
        "SELECT id, path, released_at FROM worktree_registrations "
        "WHERE repository_id = ? ORDER BY created_at, rowid",
        (repository_id,),
    ):
        paths.setdefault(str(row["path"]), []).append(
            (str(row["id"]), row["released_at"] is None)
        )
    for row in store.all(
        "SELECT workspace_path FROM contribution_destinations WHERE repository_id = ?",
        (repository_id,),
    ):
        paths.setdefault(str(row["workspace_path"]), [])
    result = []
    for path, registrations in paths.items():
        all_ids = tuple(registration_id for registration_id, _ in registrations)
        active_ids = tuple(
            registration_id for registration_id, active in registrations if active
        )
        result.append((path, all_ids, active_ids))
    return result


def _check_path(
    store: Store,
    runner: CommandRunner,
    repository_id: str,
    path: str,
    *,
    state_root: Path,
) -> dict:
    resolved = Path(path).expanduser()
    try:
        resolved = resolved.resolve()
    except OSError:
        pass
    unsafe = _unsafe_path_reason(resolved, state_root=state_root)
    if unsafe is not None:
        return {"action": "skip", "reason": unsafe}
    if not resolved.exists():
        return {"action": "missing", "reason": "path does not exist"}
    if not resolved.is_dir():
        return {"action": "skip", "reason": "path is not a directory"}
    try:
        root = Path(gitops.find_git_root(runner, resolved))
    except gitops.GitError:
        return {"action": "skip", "reason": "path is not a Git checkout"}
    if root != resolved:
        return {
            "action": "skip",
            "reason": f"path is not the Git checkout root ({root})",
        }
    state = gitops.capture_git_state(runner, resolved)
    if state.unborn:
        return {"action": "skip", "reason": "checkout has no commits"}
    if state.detached:
        return {"action": "skip", "reason": "checkout is on a detached HEAD"}
    if not state.content_complete:
        return {
            "action": "skip",
            "reason": "checkout state could not be captured completely",
        }
    if state.dirty:
        return {"action": "skip", "reason": "checkout has uncommitted changes"}
    pushed, reference = _head_on_remote(
        store, runner, resolved, repository_id, branch=state.branch
    )
    if not pushed:
        return {
            "action": "skip",
            "reason": (
                "HEAD is not contained in any remote-tracking branch; push it first"
            ),
        }
    return {"action": "delete", "reason": f"HEAD is contained in {reference}"}


def _head_on_remote(
    store: Store,
    runner: CommandRunner,
    root: Path,
    repository_id: str,
    *,
    branch: str | None,
) -> tuple[bool, str | None]:
    references: list[tuple[str, str]] = []
    for row in store.all(
        "SELECT DISTINCT d.remote, d.branch FROM contribution_destinations d "
        "JOIN worktree_registrations r ON r.task_id = d.task_id "
        "WHERE r.repository_id = ? AND r.path = ?",
        (repository_id, str(root)),
    ):
        references.append((str(row["remote"]), str(row["branch"])))
    if branch:
        references.append(("origin", branch))
    seen: set[str] = set()
    for remote, ref in references:
        name = f"refs/remotes/{remote}/{ref}"
        if name in seen:
            continue
        seen.add(name)
        resolved = gitops.run_git(
            runner, root, ["rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"]
        )
        if resolved.returncode != 0:
            continue
        ancestor = gitops.run_git(
            runner, root, ["merge-base", "--is-ancestor", "HEAD", name]
        )
        if ancestor.returncode == 0:
            return True, name
        if ancestor.returncode not in (0, 1):
            continue
    fallback = gitops.run_git(
        runner,
        root,
        ["for-each-ref", "--contains", "HEAD", "--format=%(refname)", "refs/remotes/"],
    )
    if fallback.returncode == 0:
        first = fallback.stdout.strip().splitlines()
        if first:
            return True, first[0].strip()
    return False, None


def _unsafe_path_reason(path: Path, *, state_root: Path) -> str | None:
    if path == Path(path.anchor):
        return "refusing to prune a filesystem root"
    for label, target in (
        ("home directory", Path.home()),
        ("state root", state_root),
        ("working directory", Path.cwd()),
    ):
        target = target.resolve()
        if path == target or target.is_relative_to(path):
            return f"path contains the user's {label}"
    if path.is_relative_to(state_root.resolve()):
        return "path is inside the state root"
    source = _source_checkout_root()
    if source is not None and (path == source or source.is_relative_to(path)):
        return "path contains the PearContrib checkout"
    return None


def _source_checkout_root() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".git").exists():
            return parent
    return None


def _delete_checkout(
    store: Store,
    runner: CommandRunner,
    path: str,
    registration_ids: tuple[str, ...],
    *,
    repository_id: str,
    actor: str,
) -> str | None:
    checkout = Path(path)
    admin_root = _worktree_admin_root(checkout)
    try:
        shutil.rmtree(checkout)
    except OSError as exc:
        return f"could not delete checkout: {exc}"

    now_text = store.now_text()
    with store.tx(immediate=True):
        for registration_id in registration_ids:
            row = store.one(
                "SELECT task_id, released_at FROM worktree_registrations WHERE id = ?",
                (registration_id,),
            )
            if row is None:
                continue
            if row["released_at"] is None:
                store.execute(
                    "UPDATE worktree_registrations SET released_at = ? WHERE id = ?",
                    (now_text, registration_id),
                )
            record_event(
                store,
                "worktree",
                registration_id,
                "worktree.pruned",
                task_id=str(row["task_id"]),
                payload={"path": path, "repository_id": repository_id},
                actor=actor,
            )
    if admin_root is not None:
        # Remove the stale administrative entry the deleted worktree left behind.
        gitops.run_git(runner, admin_root, ["worktree", "prune"])
    return None


def _worktree_admin_root(checkout: Path) -> Path | None:
    entry = checkout / ".git"
    if not entry.is_file():
        return None
    try:
        text = entry.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text.split(":", 1)[1].strip())
    if not gitdir.is_absolute():
        return None
    for parent in gitdir.parents:
        if parent.name == ".git":
            return parent.parent
    return None
