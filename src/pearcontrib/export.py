"""Human/JSON export with secret redaction and explicit unknowns."""

from __future__ import annotations

import json
import re
from typing import Any

from .db import Store
from .lifecycle import status_report

_SECRET_PATTERNS = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]+"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b(token|password|secret|api[_-]?key|authorization)\b\s*[:=]\s*[^\s,;]+"), r"\1=[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"), "[REDACTED_TOKEN]"),
)


def redact(text: str | None) -> str | None:
    if text is None:
        return None
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {
            key: ("[REDACTED]" if "token" in key.lower() or "secret" in key.lower() else _redact_value(item))
            for key, item in value.items()
        }
    return value


def build_report(store: Store, task_id: str) -> dict:
    status = status_report(store, task_id)
    snapshots = []
    for kind in ("dedup", "policy", "pr_state", "issue"):
        row = store.one(
            "SELECT * FROM remote_snapshots WHERE task_id = ? AND kind = ? "
            "ORDER BY fetched_at DESC, rowid DESC LIMIT 1",
            (task_id, kind),
        )
        if row is not None:
            snapshots.append(
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "fetched_at": row["fetched_at"],
                    "complete": bool(row["complete"]),
                    "truncated": bool(row["truncated"]),
                    "item_count": int(row["item_count"]),
                    "page_count": int(row["page_count"]),
                    "unknown_reason": row["unknown_reason"],
                    "source": row["source"],
                    "query": row["query"],
                }
            )
    unknowns = []
    task = status["task"]
    if task["blocked_reason"]:
        unknowns.append({"kind": "blocked", "detail": task["blocked_reason"]})
    if task["waiting_reason"]:
        unknowns.append({"kind": "waiting", "detail": task["waiting_reason"]})
    for snap in snapshots:
        if not snap["complete"]:
            unknowns.append(
                {
                    "kind": f"{snap['kind']}_incomplete",
                    "detail": snap["unknown_reason"] or "pagination incomplete",
                }
            )
    for operation in status["operations"]:
        if operation["state"] == "unknown":
            unknowns.append(
                {
                    "kind": "operation_unknown",
                    "detail": f"{operation['action']} {operation['target']}: {operation['unknown_reason']}",
                }
            )
    for check in status["checks"]:
        if check["status"] in ("stale", "blocked", "failed"):
            unknowns.append(
                {
                    "kind": f"check_{check['status']}",
                    "detail": f"{check['name']} ({check['kind']}) exit={check['exit_code']}",
                }
            )
    return {
        "task": status["task"],
        "plan": status["plan"],
        "criteria": status["criteria"],
        "review": status["review"],
        "workspace": status["workspace"],
        "checks": status["checks"],
        "evidence": status["evidence"],
        "pull_requests": status["pull_requests"],
        "snapshots": snapshots,
        "operations": status["operations"],
        "grants": status["grants"],
        "overlap": status["overlap"],
        "unknowns": unknowns,
        "limits": [
            "GitHub results are explicit about incomplete pagination; incomplete is never treated as complete.",
            "CI absence or pending state is never reported green.",
            "Local check evidence is bound to a workspace fingerprint and command receipt.",
        ],
    }


def markdown_report(store: Store, task_id: str) -> str:
    report = _redact_value(build_report(store, task_id))
    task = report["task"]
    lines = [
        f"# Contribution {task['id']}",
        "",
        f"- Title: {task['title']}",
        f"- Kind: {task['kind']}",
        f"- Stage: {task['stage']}",
        f"- Execution: {task['execution_status']}",
        f"- Outcome: {task.get('outcome')}",
        f"- Next action: {task.get('next_action')}",
        f"- Blocked: {task.get('blocked_reason')}",
        f"- Waiting: {task.get('waiting_reason')}",
        "",
        "## Plan",
    ]
    if report["plan"]:
        lines.extend(
            [
                f"- Version: {report['plan']['version']}",
                f"- Status: {report['plan']['status']}",
                f"- Scope: {report['plan']['scope']}",
            ]
        )
        for criterion in report["criteria"]:
            lines.append(
                f"- [{'x' if criterion['required'] else ' '}] {criterion['statement']}"
                f" (check: {criterion['check_kind'] or 'none'})"
            )
    else:
        lines.append("- No accepted plan")
    lines.extend(["", "## Evidence"])
    for item in report["evidence"]:
        lines.append(
            f"- {item['kind']}/{item.get('category') or 'general'}: {item['statement']} "
            f"(source: {item['source']}, current: {bool(item['current'])})"
        )
    if not report["evidence"]:
        lines.append("- None recorded")
    lines.extend(["", "## Checks"])
    for check in report["checks"]:
        lines.append(
            f"- {check['name']} [{check['kind']}] status={check['status']} "
            f"expected={check['expected']} exit={check['exit_code']} "
            f"fingerprint={check['subject_fingerprint']} log={check['log_artifact_id']}"
        )
    if not report["checks"]:
        lines.append("- None recorded")
    lines.extend(["", "## Pull requests"])
    for pr in report["pull_requests"]:
        lines.append(f"- #{pr['number']} {pr['state']} {pr['url'] or ''} head={pr['head_sha']}")
    if not report["pull_requests"]:
        lines.append("- None")
    lines.extend(["", "## Snapshots"])
    for snap in report["snapshots"]:
        lines.append(
            f"- {snap['kind']}: complete={snap['complete']} items={snap['item_count']} "
            f"unknown={snap['unknown_reason'] or 'none'}"
        )
    lines.extend(["", "## Unknowns and limits"])
    for unknown in report["unknowns"]:
        lines.append(f"- {unknown['kind']}: {unknown['detail']}")
    for limit in report["limits"]:
        lines.append(f"- LIMIT: {limit}")
    if not report["unknowns"]:
        lines.append("- No explicit unknowns recorded; absence of evidence is not proof.")
    return "\n".join(lines) + "\n"


def json_report(store: Store, task_id: str) -> str:
    return json.dumps(_redact_value(build_report(store, task_id)), indent=2, sort_keys=True)
