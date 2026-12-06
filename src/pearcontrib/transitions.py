"""Legitimate domain-stage and execution-status transitions."""

from __future__ import annotations

from .errors import ValidationError

STAGES = (
    "discovered",
    "triaged",
    "investigating",
    "planning",
    "implementing",
    "reviewing",
    "verifying",
    "publishing",
    "follow_up",
    "archived",
)
EXECUTION_STATUSES = (
    "idle",
    "queued",
    "running",
    "paused",
    "blocked",
    "waiting",
    "failed",
    "completed",
    "cancelled",
)
TERMINAL_OUTCOMES = (
    "merged",
    "closed_unmerged",
    "duplicate",
    "unsuitable",
    "withdrawn",
)
KINDS = ("bug", "feature", "docs", "perf", "chore")

_STAGE_TRANSITIONS: dict[str, set[str]] = {
    "discovered": {"triaged", "archived"},
    "triaged": {"investigating", "planning", "archived"},
    "investigating": {"planning", "archived"},
    "planning": {"implementing", "archived"},
    "implementing": {"reviewing", "verifying", "archived"},
    "reviewing": {"verifying", "implementing", "archived"},
    "verifying": {"publishing", "follow_up", "implementing", "archived"},
    "publishing": {"follow_up", "archived"},
    "follow_up": {"publishing", "archived"},
    "archived": set(),
}

_EXECUTION_TRANSITIONS: dict[str, set[str]] = {
    "idle": {"queued", "running", "paused", "blocked", "waiting"},
    "queued": {"running", "paused", "blocked", "waiting", "failed"},
    "running": {"paused", "blocked", "waiting", "failed", "idle"},
    "paused": {"queued", "running", "blocked", "waiting", "failed"},
    "blocked": {"queued", "running", "paused", "failed"},
    "waiting": {"queued", "running", "paused", "failed"},
    "failed": {"queued", "running", "paused", "blocked", "waiting", "idle"},
    "completed": set(),
    "cancelled": set(),
}


def assert_stage_transition(current: str, new: str) -> None:
    if current == new:
        return
    if current not in _STAGE_TRANSITIONS:
        raise ValidationError(f"unknown current stage: {current}")
    if new not in STAGES:
        raise ValidationError(f"unknown stage: {new}")
    if new not in _STAGE_TRANSITIONS[current]:
        raise ValidationError(f"illegal stage transition: {current} -> {new}")


def assert_execution_transition(current: str, new: str) -> None:
    if current == new:
        return
    if current not in _EXECUTION_TRANSITIONS:
        raise ValidationError(f"unknown current execution status: {current}")
    if new not in EXECUTION_STATUSES:
        raise ValidationError(f"unknown execution status: {new}")
    if new in ("completed", "cancelled"):
        # Terminal execution is only legal together with archived stage and
        # is validated by validate_task_state.
        return
    if new not in _EXECUTION_TRANSITIONS[current]:
        raise ValidationError(
            f"illegal execution transition: {current} -> {new}"
        )


def validate_task_state(
    *,
    stage: str,
    execution_status: str,
    outcome: str | None,
    next_action: str | None,
    blocked_reason: str | None,
    waiting_reason: str | None,
) -> None:
    """Enforce separation of stage, execution, and terminal outcome."""
    if stage not in STAGES:
        raise ValidationError(f"unknown stage: {stage}")
    if execution_status not in EXECUTION_STATUSES:
        raise ValidationError(f"unknown execution status: {execution_status}")
    if outcome is not None and outcome not in TERMINAL_OUTCOMES:
        raise ValidationError(f"unknown terminal outcome: {outcome}")
    if stage == "archived":
        if outcome is None:
            raise ValidationError("archived tasks require a terminal outcome")
        if execution_status not in ("completed", "cancelled"):
            raise ValidationError(
                "archived tasks require completed or cancelled execution status"
            )
    else:
        if outcome is not None:
            raise ValidationError("terminal outcome is only valid for archived tasks")
        if execution_status in ("completed", "cancelled"):
            raise ValidationError(
                "completed/cancelled execution must accompany archived stage"
            )
        if not (next_action or blocked_reason or waiting_reason):
            raise ValidationError(
                "nonterminal tasks require an actionable next_action, "
                "blocked_reason, or waiting_reason"
            )
    if execution_status == "blocked" and not blocked_reason:
        raise ValidationError("blocked execution requires blocked_reason")
    if execution_status == "waiting" and not waiting_reason:
        raise ValidationError("waiting execution requires waiting_reason")


def assert_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValidationError(f"unknown contribution kind: {kind}")
