"""Authorized local workspace preparation and Git destination attestation."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from . import worktrees
from .db import Store
from .errors import NotFoundError, ValidationError
from .events import record_event
from .gitops import (
    concrete_url_resolution,
    current_branch,
    current_push_urls,
    current_remote_url,
    prepare_clone,
    create_worktree_branch,
)
from .ids import canonical_json
from .repositories import get_repository
from .subprocess_runner import CommandRunner
from .tasks import get_task


def record_destination(
    store: Store,
    *,
    task_id: str,
    repository_id: str,
    branch: str,
    workspace_path: str,
    remote: str = "origin",
    base_branch: str | None = None,
    head_owner: str | None = None,
    head_repository: str | None = None,
    metadata: dict | None = None,
    actor: str = "engine",
) -> None:
    task = get_task(store, task_id)
    if task["repository_id"] != repository_id:
        raise ValidationError("task does not belong to the repository")
    get_repository(store, repository_id)
    if not branch.strip() or not remote.strip():
        raise ValidationError("destination branch and remote must be non-empty")
    now = store.now_text()
    previous = store.one(
        "SELECT * FROM contribution_destinations WHERE task_id = ?", (task_id,)
    )
    target_changed = previous is not None and (
        previous["repository_id"] != repository_id
        or previous["head_owner"] != head_owner
        or previous["head_repository"] != head_repository
        or previous["remote"] != remote
        or previous["branch"] != branch
        or previous["base_branch"] != base_branch
        or str(previous["workspace_path"]) != str(Path(workspace_path).expanduser().resolve())
    )
    with store.tx(immediate=True):
        if target_changed:
            store.execute(
                "UPDATE checks SET status = 'stale', "
                "status_reason = 'contribution destination changed' "
                "WHERE task_id = ? AND status <> 'stale'",
                (task_id,),
            )
            store.execute(
                "UPDATE reviews SET status = 'stale' "
                "WHERE task_id = ? AND status = 'current'",
                (task_id,),
            )
            store.execute(
                "UPDATE evidence SET current = 0, superseded_at = ?, "
                "supersede_reason = 'contribution destination changed' "
                "WHERE task_id = ? AND current = 1 AND subject_fingerprint IS NOT NULL",
                (now, task_id),
            )
            store.execute(
                "UPDATE grants SET revoked_at = ? "
                "WHERE task_id = ? AND revoked_at IS NULL",
                (now, task_id),
            )
        store.execute(
            """
            INSERT INTO contribution_destinations(
                task_id, repository_id, head_owner, head_repository, remote,
                branch, base_branch, workspace_path, metadata_json,
                created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                repository_id = excluded.repository_id,
                head_owner = excluded.head_owner,
                head_repository = excluded.head_repository,
                remote = excluded.remote,
                branch = excluded.branch,
                base_branch = excluded.base_branch,
                workspace_path = excluded.workspace_path,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            """,
            (
                task_id,
                repository_id,
                head_owner,
                head_repository,
                remote,
                branch,
                base_branch,
                str(Path(workspace_path).expanduser().resolve()),
                canonical_json(metadata or {}),
                now,
                now,
            ),
        )
        record_event(
            store,
            "task",
            task_id,
            "task.destination_recorded",
            task_id=task_id,
            payload={"branch": branch, "remote": remote},
            actor=actor,
        )


def get_destination(store: Store, task_id: str):
    return store.one(
        "SELECT * FROM contribution_destinations WHERE task_id = ?", (task_id,)
    )


def canonical_github_remote(url: str | None) -> tuple[str, str] | None:
    """Parse GitHub HTTPS, ssh://, and scp-like remotes into owner/name.

    The host and path shape are canonicalized so suffix tricks, user-info,
    extra path segments, and unrelated hosts cannot masquerade as the recorded
    provider target.
    """
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text or any(character.isspace() for character in text) or "\\" in text:
        return None
    if text.startswith("git@"):
        user_host, separator, path = text.partition(":")
        if (
            not separator
            or user_host.casefold() != "git@github.com"
            or ":" in path
        ):
            return None
    elif text.startswith("ssh://"):
        parsed = urlsplit(text)
        if parsed.scheme != "ssh" or (parsed.hostname or "").casefold() != "github.com":
            return None
        if parsed.username not in (None, "git") or parsed.password is not None:
            return None
        if parsed.port not in (None, 22):
            return None
        if parsed.query or parsed.fragment:
            return None
        path = parsed.path
    elif text.startswith("https://"):
        parsed = urlsplit(text)
        if parsed.scheme != "https" or (parsed.hostname or "").casefold() != "github.com":
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.port not in (None, 443):
            return None
        if parsed.query or parsed.fragment:
            return None
        path = parsed.path
    else:
        return None
    if "%" in path:
        return None
    path = path.strip("/")
    if path.casefold().endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or not all(parts) or any(part in (".", "..") for part in parts):
        return None
    owner, name = parts
    return owner, name


def _local_source_match(remote_url: str, local_source: str | None) -> bool:
    if not local_source:
        return False
    value = remote_url.rstrip("/")
    if value.startswith("file://"):
        value = value[7:]
    try:
        return (
            Path(value).expanduser().resolve()
            == Path(str(local_source)).expanduser().resolve()
        )
    except OSError:
        return False


def _destination_local_source(destination) -> str | None:
    if destination is None:
        return None
    try:
        import json

        metadata = json.loads(destination["metadata_json"] or "{}")
    except Exception:
        return None
    value = metadata.get("source_path")
    return value if isinstance(value, str) and value else None


def _effective_push_choice(
    push_urls: list[str],
    *,
    remote: str,
    expected_owner: str,
    expected_name: str,
    local_source: str | None,
) -> dict:
    """Select exactly one effective push destination and classify it."""
    if not push_urls:
        raise ValidationError(
            f"destination remote {remote!r} has no effective push URL"
        )
    if len(push_urls) > 1:
        raise ValidationError(
            f"destination remote {remote!r} has multiple effective push URLs; "
            "publication target is ambiguous"
        )
    push_url = push_urls[0]
    matches_local = _local_source_match(push_url, local_source)
    parsed = canonical_github_remote(push_url)
    matches_head = bool(
        parsed
        and parsed[0].casefold() == expected_owner.casefold()
        and parsed[1].casefold() == expected_name.casefold()
    )
    if not (matches_local or matches_head):
        raise ValidationError(
            f"effective push target {push_url!r} does not match recorded head "
            f"{expected_owner}/{expected_name} or the recorded local source"
        )
    return {
        "push_url": push_url,
        "push_urls": push_urls,
        "matches_local": matches_local,
        "matches_head": matches_head,
        "local_only": matches_local and not matches_head,
    }


def require_stable_push_url(
    runner: CommandRunner,
    *,
    workspace_path: str,
    push_url: str,
) -> dict:
    """Prove a concrete URL cannot be rewritten to another target by Git.

    Git applies insteadOf/pushInsteadOf again to an explicit URL passed to
    ``ls-remote`` or ``push``. Fetch resolution is inspected with
    ``git ls-remote --get-url`` (no transport). Push rewrite prefixes are read
    from fully effective ``url.*.pushInsteadOf`` config records. Because Git's
    push rule selection is deliberately not reimplemented here, any matching
    push prefix is treated as an unresolved potential rewrite and blocks the
    transport, even when the mapping would be an identity.
    """
    workspace = str(Path(workspace_path).expanduser().resolve())
    try:
        resolution = concrete_url_resolution(runner, workspace, push_url)
    except Exception as exc:
        raise ValidationError(
            f"could not verify that resolved push URL {push_url!r} is stable "
            f"under Git fetch and push rewrite rules: {exc}"
        ) from exc
    fetch_urls = resolution["fetch"]
    push_urls = resolution["push"]
    push_rewrite_matches = resolution.get("push_rewrite_matches", [])
    if push_rewrite_matches:
        raise ValidationError(
            f"resolved push URL {push_url!r} is rewritten again by Git "
            "configuration: configured url.*.pushInsteadOf prefix(es) could "
            f"match the concrete URL ({', '.join(push_rewrite_matches)}). The "
            "effective push target is not computed here, so refusing because "
            "the write could target a different repository. Remove or narrow "
            "the layered url.*.pushInsteadOf rule(s)."
        )
    if fetch_urls != [push_url] or push_urls != [push_url]:
        raise ValidationError(
            f"resolved push URL {push_url!r} is rewritten again by Git "
            f"configuration (fetch -> {fetch_urls!r}, push -> {push_urls!r}); "
            "refusing because the write could target a different repository. "
            "Remove or narrow the layered url.*.insteadOf/pushInsteadOf rules."
        )
    return resolution


def validate_push_destination(
    store: Store,
    runner: CommandRunner,
    *,
    task_id: str,
    workspace_path: str,
    remote: str,
    head_owner: str | None = None,
    head_repository: str | None = None,
    allow_local_source_without_remote: bool = False,
) -> dict:
    """Validate Git's real push destination before any publication write.

    This deliberately follows pushurl, multiple push destinations, and
    url.*.pushInsteadOf/insteadOf rewrites through Git itself, then checks the
    chosen concrete URL for the rewrite that a second transport would apply. A
    matching push rewrite prefix is conservatively rejected without guessing
    the uncomputed target. A missing contribution_destinations row does not
    bypass the check: callers supply the intended head from the current
    publication request.
    """
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    destination = get_destination(store, task_id)
    local_source = _destination_local_source(destination)
    expected_owner = head_owner or str(repository["owner"])
    expected_name = head_repository or str(repository["name"])
    workspace_path = str(Path(workspace_path).expanduser().resolve())
    fetch_url = current_remote_url(runner, workspace_path, remote)
    push_urls = current_push_urls(runner, workspace_path, remote)
    if not push_urls:
        if (
            allow_local_source_without_remote
            and local_source
            and Path(local_source).expanduser().is_dir()
        ):
            return {
                "remote": remote,
                "workspace_path": workspace_path,
                "fetch_url": fetch_url,
                "push_url": None,
                "push_urls": [],
                "expected_owner": expected_owner,
                "expected_name": expected_name,
                "local_source": local_source,
                "local_only": True,
            }
        raise ValidationError(
            f"destination remote {remote!r} has no effective push URL"
        )
    choice = _effective_push_choice(
        push_urls,
        remote=remote,
        expected_owner=expected_owner,
        expected_name=expected_name,
        local_source=local_source,
    )
    require_stable_push_url(
        runner,
        workspace_path=workspace_path,
        push_url=str(choice["push_url"]),
    )
    return {
        "remote": remote,
        "workspace_path": workspace_path,
        "fetch_url": fetch_url,
        "expected_owner": expected_owner,
        "expected_name": expected_name,
        "local_source": local_source,
        **choice,
    }


def attest_destination(
    store: Store,
    runner: CommandRunner,
    *,
    task_id: str,
    workspace_path: str,
    remote: str | None = None,
    branch: str | None = None,
) -> dict:
    """Verify the Git checkout and remote against the recorded destination."""
    destination = get_destination(store, task_id)
    if destination is None:
        raise NotFoundError("no contribution destination recorded for this task")
    task = get_task(store, task_id)
    repository = get_repository(store, str(task["repository_id"]))
    workspace_path = str(Path(workspace_path).expanduser().resolve())
    if workspace_path != str(destination["workspace_path"]):
        raise ValidationError("workspace does not match the recorded destination")
    recorded_remote = str(destination["remote"])
    recorded_branch = str(destination["branch"])
    if remote is not None and str(remote) != recorded_remote:
        raise ValidationError(
            f"remote override {remote!r} does not match recorded destination "
            f"{recorded_remote!r}"
        )
    if branch is not None and str(branch) != recorded_branch:
        raise ValidationError(
            f"branch override {branch!r} does not match recorded destination "
            f"{recorded_branch!r}"
        )
    expected_remote = recorded_remote
    expected_branch = recorded_branch
    actual_branch = current_branch(runner, workspace_path)
    if actual_branch != expected_branch:
        raise ValidationError(
            f"workspace branch {actual_branch!r} does not match destination {expected_branch!r}"
        )
    expected_owner = str(destination["head_owner"] or repository["owner"])
    expected_name = str(destination["head_repository"] or repository["name"])
    push = validate_push_destination(
        store,
        runner,
        task_id=task_id,
        workspace_path=workspace_path,
        remote=expected_remote,
        head_owner=expected_owner,
        head_repository=expected_name,
        allow_local_source_without_remote=True,
    )
    return {
        "task_id": task_id,
        "workspace_path": workspace_path,
        "branch": actual_branch,
        "remote": expected_remote,
        "remote_url": push["fetch_url"],
        "fetch_url": push["fetch_url"],
        "push_url": push["push_url"],
        "push_urls": push["push_urls"],
        "repository": f"{expected_owner}/{expected_name}",
        "local_source": push["local_source"],
        "attested": True,
        "local_only": push["local_only"],
    }


def prepare_clone_destination(
    store: Store,
    runner,
    *,
    task_id: str,
    repository_id: str,
    source_path: str,
    destination: str,
    branch: str,
    base_ref: str,
    owner: str,
    remote: str = "origin",
    head_owner: str | None = None,
    head_repository: str | None = None,
    base_branch: str | None = None,
) -> dict:
    task = get_task(store, task_id)
    if task["repository_id"] != repository_id:
        raise ValidationError("task does not belong to the repository")
    root = prepare_clone(runner, source_path, destination, branch=branch, base_ref=base_ref)
    worktrees.register_worktree(
        store,
        task_id=task_id,
        repository_id=repository_id,
        path=root,
        owner=owner,
        base_ref=base_ref,
    )
    record_destination(
        store,
        task_id=task_id,
        repository_id=repository_id,
        branch=branch,
        workspace_path=root,
        remote=remote,
        base_branch=base_branch,
        head_owner=head_owner,
        head_repository=head_repository,
        metadata={"source_path": str(Path(source_path).expanduser().resolve())},
        actor=owner,
    )
    state = worktrees.capture_owned_workspace(
        store,
        runner,
        task_id=task_id,
        repository_id=repository_id,
        path=root,
        owner=owner,
    )
    attested = attest_destination(store, runner, task_id=task_id, workspace_path=root)
    return {"workspace": root, "fingerprint": state.fingerprint, "attestation": attested}


def prepare_worktree_destination(
    store: Store,
    runner,
    *,
    task_id: str,
    repository_id: str,
    repository_path: str,
    destination: str,
    branch: str,
    base_ref: str,
    owner: str,
    remote: str = "origin",
    head_owner: str | None = None,
    head_repository: str | None = None,
    base_branch: str | None = None,
) -> dict:
    task = get_task(store, task_id)
    if task["repository_id"] != repository_id:
        raise ValidationError("task does not belong to the repository")
    root = create_worktree_branch(
        runner,
        repository_path,
        destination,
        base_ref,
        branch=branch,
    )
    worktrees.register_worktree(
        store,
        task_id=task_id,
        repository_id=repository_id,
        path=root,
        owner=owner,
        base_ref=base_ref,
    )
    record_destination(
        store,
        task_id=task_id,
        repository_id=repository_id,
        branch=branch,
        workspace_path=root,
        remote=remote,
        base_branch=base_branch,
        head_owner=head_owner,
        head_repository=head_repository,
        metadata={"source_path": str(Path(repository_path).expanduser().resolve())},
        actor=owner,
    )
    state = worktrees.capture_owned_workspace(
        store,
        runner,
        task_id=task_id,
        repository_id=repository_id,
        path=root,
        owner=owner,
    )
    attested = attest_destination(store, runner, task_id=task_id, workspace_path=root)
    return {"workspace": root, "fingerprint": state.fingerprint, "attestation": attested}
