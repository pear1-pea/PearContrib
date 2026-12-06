"""Explicit, scoped, revocable authorization grants.

There is no ambient remote write authority. Grants are rechecked against the
current identity, repository identity, task, plan, fingerprint, and target at
the moment of a side effect.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .db import Store
from .errors import AuthorizationError, NotFoundError, ValidationError
from .events import record_event
from .fingerprint import repository_fingerprint
from .ids import canonical_json, new_id, parse_time
from .repositories import get_repository
from .util import require_text

ACTIONS = (
    "read",
    "local_execute",
    "commit",
    "fork",
    "push",
    "create_pr",
    "comment",
    "rerun_ci",
    "merge",
    "force_push",
    "delete",
    "deliver",
)
DELIVER_IMPLIED = frozenset(
    {"commit", "fork", "push", "create_pr", "comment", "rerun_ci"}
)
# Destructive or merge actions are never implied by "deliver"; grants must
# name merge, force_push, or delete explicitly.


@dataclass(frozen=True)
class Authorization:
    action: str
    grant_id: str | None
    read_only: bool


def expand_actions(actions: Iterable[str]) -> set[str]:
    expanded: set[str] = set()
    for action in actions:
        if action == "deliver":
            expanded.update(DELIVER_IMPLIED)
        else:
            expanded.add(action)
    return expanded


class Authorizer:
    def __init__(self, store: Store) -> None:
        self.store = store

    def grant(
        self,
        *,
        identity: str,
        repository_id: str,
        actions: Iterable[str],
        task_id: str | None = None,
        plan_id: str | None = None,
        subject_fingerprint: str | None = None,
        target: dict[str, Any] | None = None,
        expires_at: str | None = None,
        created_by: str | None = None,
        reason: str | None = None,
        actor: str = "engine",
    ) -> str:
        identity = require_text(identity, "identity")
        repository = get_repository(self.store, repository_id)
        action_set = set(actions)
        if isinstance(actions, str):
            raise ValidationError("actions must be a collection, not a string")
        if not action_set:
            raise ValidationError("an authorization grant needs at least one action")
        unknown = action_set - set(ACTIONS)
        if unknown:
            raise ValidationError(f"unknown authorization actions: {sorted(unknown)}")
        if task_id is not None:
            task = self.store.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
            if task is None or task["repository_id"] != repository_id:
                raise ValidationError("grant task does not belong to the repository")
        if plan_id is not None:
            if task_id is None:
                raise ValidationError("a plan-scoped grant must also be task-scoped")
            plan = self.store.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
            if plan is None or (task_id is not None and plan["task_id"] != task_id):
                raise ValidationError("grant plan does not belong to the task")
            if plan["status"] != "accepted":
                raise ValidationError("grant plan must be currently accepted")
        now = self.store.now()
        if expires_at is not None:
            try:
                expiry = parse_time(expires_at)
            except ValueError as exc:
                raise ValidationError("grant expiry must be ISO-8601") from exc
            if expiry <= now:
                raise ValidationError("grant expiry must be in the future")
        grant_id = new_id("grant")
        fingerprint = repository_fingerprint(
            str(repository["provider"]),
            repository["github_id"],
            str(repository["owner"]),
            str(repository["name"]),
        )
        with self.store.tx(immediate=True):
            self.store.execute(
                """
                INSERT INTO grants(id, identity, repository_id, task_id,
                                   repository_fingerprint, plan_id,
                                   subject_fingerprint, target_json, expires_at,
                                   created_by, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grant_id,
                    identity,
                    repository_id,
                    task_id,
                    fingerprint,
                    plan_id,
                    subject_fingerprint,
                    canonical_json(target) if target is not None else None,
                    expires_at,
                    created_by,
                    reason,
                    self.store.now_text(),
                ),
            )
            for action in sorted(action_set):
                self.store.execute(
                    "INSERT INTO grant_actions(grant_id, action) VALUES (?, ?)",
                    (grant_id, action),
                )
            record_event(
                self.store,
                "grant",
                grant_id,
                "grant.created",
                task_id=task_id,
                payload={
                    "identity": identity,
                    "repository_id": repository_id,
                    "actions": sorted(action_set),
                    "expires_at": expires_at,
                },
                actor=actor,
            )
        return grant_id

    def revoke(self, grant_id: str, *, actor: str = "engine") -> None:
        row = self.store.one("SELECT * FROM grants WHERE id = ?", (grant_id,))
        if row is None:
            raise NotFoundError(f"grant not found: {grant_id}")
        if row["revoked_at"] is not None:
            return
        with self.store.tx(immediate=True):
            self.store.execute(
                "UPDATE grants SET revoked_at = ? WHERE id = ?",
                (self.store.now_text(), grant_id),
            )
            record_event(
                self.store,
                "grant",
                grant_id,
                "grant.revoked",
                task_id=row["task_id"],
                actor=actor,
            )

    def _actions_for(self, grant_id: str) -> set[str]:
        rows = self.store.all(
            "SELECT action FROM grant_actions WHERE grant_id = ?", (grant_id,)
        )
        return expand_actions(str(row["action"]) for row in rows)

    def require(
        self,
        *,
        identity: str,
        action: str,
        repository_id: str,
        task_id: str | None = None,
        plan_id: str | None = None,
        subject_fingerprint: str | None = None,
        target: dict[str, Any] | None = None,
        grant_id: str | None = None,
    ) -> Authorization:
        """Authorize an action now, using current repository and plan identity."""
        if action not in ACTIONS:
            raise ValidationError(f"unknown authorization action: {action}")
        if action == "read":
            return Authorization(action="read", grant_id=None, read_only=True)
        identity = require_text(identity, "identity")
        repository = get_repository(self.store, repository_id)
        current_fingerprint = repository_fingerprint(
            str(repository["provider"]),
            repository["github_id"],
            str(repository["owner"]),
            str(repository["name"]),
        )
        params: list[Any] = [identity, repository_id]
        sql = """
            SELECT * FROM grants
             WHERE identity = ? AND repository_id = ? AND revoked_at IS NULL
        """
        if grant_id is not None:
            sql += " AND id = ?"
            params.append(grant_id)
        sql += " ORDER BY created_at DESC, id DESC"
        candidates = self.store.all(sql, params)
        now = self.store.now()
        for grant in candidates:
            if grant["repository_fingerprint"] != current_fingerprint:
                continue
            grant_task = grant["task_id"]
            if grant_task is not None and grant_task != task_id:
                continue
            if grant["plan_id"] is not None:
                if plan_id != grant["plan_id"]:
                    continue
                plan = self.store.one(
                    "SELECT * FROM plans WHERE id = ? AND task_id = ?",
                    (grant["plan_id"], grant_task or task_id),
                )
                if plan is None or plan["status"] != "accepted":
                    continue
            if grant["subject_fingerprint"] is not None:
                if subject_fingerprint != grant["subject_fingerprint"]:
                    continue
            if grant["target_json"] is not None:
                if target is None or canonical_json(target) != grant["target_json"]:
                    continue
            if grant["expires_at"] is not None and now >= parse_time(grant["expires_at"]):
                continue
            if action not in self._actions_for(str(grant["id"])):
                continue
            return Authorization(action=action, grant_id=str(grant["id"]), read_only=False)
        raise AuthorizationError(
            f"no valid grant for identity {identity!r} to {action} on repository "
            f"{repository_id} (task={task_id}, plan={plan_id})"
        )

    def is_allowed(self, **kwargs) -> bool:
        try:
            self.require(**kwargs)
            return True
        except AuthorizationError:
            return False
