"""Shared test fixtures: fake clocks, temporary state, and builders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from pearcontrib import evidence, leases, plans, pull_requests, reviews
from pearcontrib.ids import format_time
from pearcontrib.repositories import create_candidate, create_repository
from pearcontrib.service import Core
from pearcontrib.tasks import create_task
from pearcontrib.workspaces import record_workspace

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current += timedelta(seconds=seconds)

    def iso(self) -> str:
        return format_time(self.current)


def open_core(root: Path, clock: FakeClock, *, recover_on_open: bool = False) -> Core:
    return Core.open(root, clock=clock, recover_on_open=recover_on_open)


def make_repository(core: Core, *, owner: str = "acme", name: str = "widget", github_id: str = "1001"):
    return create_repository(
        core.store, owner=owner, name=name, github_id=github_id, default_branch="main"
    )


def make_candidate(core: Core, repository_id: str, **kwargs):
    return create_candidate(
        core.store,
        repository_id=repository_id,
        source=kwargs.pop("source", "issue"),
        title=kwargs.pop("title", "Improve widget handling"),
        source_ref=kwargs.pop("source_ref", "42"),
        url=kwargs.pop("url", "https://example.invalid/acme/widget/issues/42"),
        **kwargs,
    )


def make_task(
    core: Core,
    repository_id: str,
    *,
    kind: str = "feature",
    stage: str = "verifying",
    title: str = "Implement widget behavior",
    next_action: str | None = "run verification",
    **kwargs,
):
    return create_task(
        core.store,
        repository_id=repository_id,
        kind=kind,
        title=title,
        stage=stage,
        next_action=next_action,
        **kwargs,
    )


def make_plan(
    core: Core,
    task_id: str,
    *,
    criteria: list | None = None,
    scope: str = "Widget behavior and its tests only",
    accept: bool = True,
    accepted_by: str = "maintainer",
):
    criteria = criteria or [{"statement": "Behavior works", "check_kind": "acceptance"}]
    plan_id = plans.create_plan(
        core.store, task_id=task_id, scope=scope, criteria=criteria
    )
    if accept:
        plans.accept_plan(core.store, plan_id, accepted_by=accepted_by)
    return plan_id


def make_workspace(
    core: Core,
    task_id: str,
    *,
    head_sha: str = HEAD_SHA,
    base_sha: str = BASE_SHA,
    dirty: bool = False,
    untracked: str = "untracked-0",
    environment: str = "py311-tests",
    tracked_diff_hash: str | None = None,
    index_diff_hash: str | None = None,
    content_complete: bool = True,
):
    workspace_path = core.paths.root.parent / "workspaces" / task_id
    workspace_path.mkdir(parents=True, exist_ok=True)
    return record_workspace(
        core.store,
        task_id=task_id,
        path=str(workspace_path),
        base_sha=base_sha,
        head_sha=head_sha,
        dirty=dirty,
        untracked_fingerprint=untracked,
        environment_fingerprint=environment,
        tracked_diff_hash=tracked_diff_hash or f"tracked-{head_sha}-{int(dirty)}",
        index_diff_hash=index_diff_hash or f"index-{base_sha}-{int(dirty)}",
        content_complete=content_complete,
    )


def make_log(core: Core, data: bytes = b"command log\n"):
    return core.artifacts.put_bytes(data, media_type="text/plain", original_name="log.txt")


def make_check(
    core: Core,
    task_id: str,
    plan_id: str,
    fingerprint: str,
    *,
    kind: str = "acceptance",
    name: str | None = None,
    status: str = "passed",
    expected: str = "pass",
    exit_code: int | None = 0,
    environment_failure: bool = False,
    commands: list[str] | None = None,
    log_artifact_id: str | None = None,
    reason: str | None = None,
):
    if log_artifact_id is None and status in ("passed", "failed"):
        log_artifact_id = make_log(core)
    return evidence.record_check(
        core.store,
        task_id=task_id,
        plan_id=plan_id,
        name=name or f"{kind}-check",
        kind=kind,
        status=status,
        expected=expected,
        commands=commands or ["python3 -m unittest"],
        exit_code=exit_code,
        log_artifact_id=log_artifact_id,
        environment_failure=environment_failure,
        subject_fingerprint=fingerprint,
        reason=reason,
    )


def make_observation(
    core: Core,
    task_id: str,
    category: str,
    fingerprint: str,
    *,
    statement: str | None = None,
):
    return evidence.record_observation(
        core.store,
        task_id=task_id,
        category=category,
        statement=statement or f"{category} observation",
        source="gh",
        subject_fingerprint=fingerprint,
    )


def make_review(
    core: Core,
    task_id: str,
    plan_id: str,
    fingerprint: str,
    *,
    decision: str = "approved",
    reviewer: str = "maintainer",
):
    return reviews.create_review(
        core.store,
        task_id=task_id,
        plan_id=plan_id,
        reviewer=reviewer,
        decision=decision,
        subject_fingerprint=fingerprint,
    )


def make_grant(
    core: Core,
    repository_id: str,
    *,
    task_id: str | None = None,
    plan_id: str | None = None,
    identity: str = "alice",
    actions: tuple[str, ...] = ("create_pr",),
    subject_fingerprint: str | None = None,
    target: dict | None = None,
    expires_at: str | None = None,
):
    return core.authorizer.grant(
        identity=identity,
        repository_id=repository_id,
        task_id=task_id,
        plan_id=plan_id,
        actions=actions,
        subject_fingerprint=subject_fingerprint,
        target=target,
        expires_at=expires_at,
        created_by="maintainer",
    )


def make_lease(core: Core, task_id: str, *, owner: str = "worker", ttl: int = 3600):
    acquired = leases.acquire_work_leases(core.store, task_id, owner, ttl)
    return {lease.resource: lease for lease in acquired}


def make_pull_request(core: Core, task_id: str, number: int = 7):
    return pull_requests.record_pull_request(
        core.store,
        task_id=task_id,
        number=number,
        url=f"https://example.invalid/acme/widget/pull/{number}",
        state="open",
        head_sha=HEAD_SHA,
        base_branch="main",
    )
