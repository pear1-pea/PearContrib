"""Full phase-2 argparse CLI. No shell, no implicit remote effects."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .backup import restore_backup
from .errors import ValidationError
from .github import GhClient
from .service import Core
from .subprocess_runner import SubprocessRunner


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pearcontrib",
        description="Local, traceable open-source contribution workflow.",
    )
    parser.add_argument(
        "--state-dir",
        "--home",
        dest="state_dir",
        default=None,
        help="state root (default: $PEARCONTRIB_HOME or XDG data directory)",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("version", help="print version")

    doctor = sub.add_parser("doctor", help="check state and adapter health")
    doctor.set_defaults(handler="doctor")
    sub.add_parser("recover", help="expire leases and flag interrupted work").set_defaults(handler="recover")
    sub.add_parser("backup", help="create a local backup").set_defaults(handler="backup")
    restore = sub.add_parser("restore", help="restore backup into a new state root")
    restore.add_argument("backup")
    restore.add_argument("target")
    restore.set_defaults(handler="restore")

    repo = sub.add_parser("repo", help="inspect or add repositories")
    repo_sub = repo.add_subparsers(dest="repo_command", required=True)
    repo_add = repo_sub.add_parser("add", help="register a repository without network")
    repo_add.add_argument("--owner", required=True)
    repo_add.add_argument("--name", required=True)
    repo_add.add_argument("--github-id")
    repo_add.add_argument("--default-branch", default=None)
    repo_add.set_defaults(handler="repo_add")
    repo_list = repo_sub.add_parser("list", help="list repositories")
    repo_list.set_defaults(handler="repo_list")
    repo_prune = repo_sub.add_parser(
        "prune", help="report or delete checkouts of repositories with no recent activity"
    )
    repo_prune.add_argument("--stale-days", type=int, default=14)
    repo_prune.add_argument(
        "--repository",
        action="append",
        dest="repository_ids",
        default=None,
        help="repository id to check; repeat for multiple repositories",
    )
    repo_prune.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="delete eligible checkouts (default: report only)",
    )
    repo_prune.set_defaults(handler="repo_prune", dry_run=True)

    discover = sub.add_parser("discover", help="discover an issue and its full thread")
    discover.add_argument("--repo", required=True, help="OWNER/NAME")
    discover.add_argument("--issue", type=int, required=True)
    discover.add_argument("--create-task", action="store_true")
    discover.add_argument("--kind", choices=("bug", "feature", "docs", "perf", "chore"))
    discover.set_defaults(handler="discover")

    screen = sub.add_parser("screen", help="bounded repository issue search")
    screen.add_argument("--repo", required=True, help="OWNER/NAME")
    screen.add_argument("--query", default="", help="issue search terms")
    screen.add_argument("--state", choices=("open", "closed", "all"), default="open")
    screen.add_argument("--limit", type=int, default=50)
    screen.set_defaults(handler="discover_search")

    candidate = sub.add_parser("candidate", help="list/show/revisit screened candidates")
    candidate_sub = candidate.add_subparsers(dest="candidate_command", required=True)
    candidate_list = candidate_sub.add_parser("list")
    candidate_list.add_argument("--repository-id")
    candidate_list.add_argument("--repo")
    candidate_list.add_argument("--status")
    candidate_list.set_defaults(handler="candidate_list")
    candidate_show = candidate_sub.add_parser("show")
    candidate_show.add_argument("candidate_id")
    candidate_show.set_defaults(handler="candidate_show")
    candidate_revisit = candidate_sub.add_parser("revisit")
    candidate_revisit.add_argument("candidate_id")
    candidate_revisit.add_argument("--rationale", required=True)
    candidate_revisit.add_argument("--revisit-after")
    candidate_revisit.set_defaults(handler="candidate_revisit")

    triage = sub.add_parser("triage", help="record an explicit candidate assessment")
    triage.add_argument("candidate")
    triage.add_argument(
        "--verdict",
        required=True,
        choices=("ready", "reject", "revisit", "needs_investigation"),
    )
    triage.add_argument("--rationale", required=True)
    triage.add_argument("--revisit-after")
    triage.set_defaults(handler="triage")

    task = sub.add_parser("task", help="create/list/show contribution tasks")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    task_create = task_sub.add_parser("create")
    task_create.add_argument("--repository-id", required=True)
    task_create.add_argument("--candidate")
    task_create.add_argument("--kind", required=True, choices=("bug", "feature", "docs", "perf", "chore"))
    task_create.add_argument("--title", required=True)
    task_create.add_argument("--priority", type=int, default=100)
    task_create.set_defaults(handler="task_create")
    task_list = task_sub.add_parser("list")
    task_list.add_argument("--repository-id")
    task_list.add_argument("--stage")
    task_list.set_defaults(handler="task_list")
    task_show = task_sub.add_parser("show")
    task_show.add_argument("task_id")
    task_show.set_defaults(handler="task_show")
    task_advance = task_sub.add_parser("advance", help="move to a legitimate next stage")
    task_advance.add_argument("task_id")
    task_advance.add_argument(
        "--stage",
        required=True,
        choices=(
            "triaged",
            "investigating",
            "planning",
            "implementing",
            "reviewing",
            "verifying",
            "publishing",
            "follow_up",
        ),
    )
    task_advance.add_argument("--next-action")
    task_advance.set_defaults(handler="task_advance")

    workspace = sub.add_parser("workspace", help="register and capture worktrees")
    ws_sub = workspace.add_subparsers(dest="workspace_command", required=True)
    ws_record = ws_sub.add_parser("record")
    ws_record.add_argument("task_id")
    ws_record.add_argument("--path", required=True)
    ws_record.add_argument("--owner", required=True)
    ws_record.add_argument("--base-ref")
    ws_record.set_defaults(handler="workspace_record")
    ws_list = ws_sub.add_parser("list")
    ws_list.add_argument("task_id")
    ws_list.set_defaults(handler="workspace_list")
    ws_release = ws_sub.add_parser("release")
    ws_release.add_argument("registration_id")
    ws_release.set_defaults(handler="workspace_release")
    ws_prepare = ws_sub.add_parser("prepare")
    ws_prepare.add_argument("task_id")
    ws_prepare.add_argument("--source", required=True)
    ws_prepare.add_argument("--destination", required=True)
    ws_prepare.add_argument("--branch", required=True)
    ws_prepare.add_argument("--base-ref", default="HEAD")
    ws_prepare.add_argument("--owner", required=True)
    ws_prepare.add_argument("--remote", default="origin")
    ws_prepare.add_argument("--base-branch")
    ws_prepare.add_argument("--head-owner")
    ws_prepare.add_argument("--head-repository")
    ws_prepare.add_argument("--from-worktree", action="store_true")
    ws_prepare.set_defaults(handler="workspace_prepare")
    ws_destination = ws_sub.add_parser("destination")
    ws_destination.add_argument("task_id")
    ws_destination.set_defaults(handler="destination_show")

    fork = sub.add_parser("fork", help="create or reconcile the contribution fork")
    fork.add_argument("task_id")
    fork.add_argument("--identity", required=True)
    fork.add_argument("--owner", required=True)
    fork.add_argument("--upstream-owner")
    fork.add_argument("--upstream-name")
    fork.add_argument("--dry-run", action="store_true")
    fork.set_defaults(handler="fork_create")

    investigate = sub.add_parser("investigate", help="refresh dedup and policy observations")
    investigate.add_argument("task_id")
    investigate.add_argument("--query")
    investigate.set_defaults(handler="investigate")

    overlap = sub.add_parser("overlap", help="record an overlap disposition")
    overlap.add_argument("task_id")
    overlap.add_argument(
        "--disposition",
        required=True,
        choices=("duplicate", "partial", "continue_with_reason"),
    )
    overlap.add_argument("--reason", required=True)
    overlap.add_argument("--source", default="dedup")
    overlap.set_defaults(handler="overlap")

    plan = sub.add_parser("plan", help="show, create, or accept plans")
    plan_sub = plan.add_subparsers(dest="plan_command", required=True)
    plan_show = plan_sub.add_parser("show")
    plan_show.add_argument("task_id")
    plan_show.set_defaults(handler="plan_show")
    plan_create = plan_sub.add_parser("create")
    plan_create.add_argument("task_id")
    plan_create.add_argument("--scope", required=True)
    plan_create.add_argument("--summary")
    plan_create.add_argument("--criterion", action="append", default=[], help="statement or statement|check_kind")
    plan_create.set_defaults(handler="plan_create")
    plan_accept = plan_sub.add_parser("accept")
    plan_accept.add_argument("plan_id")
    plan_accept.add_argument("--by", required=True)
    plan_accept.set_defaults(handler="plan_accept")

    check = sub.add_parser("check", help="configure and run local checks")
    check_sub = check.add_subparsers(dest="check_command", required=True)
    check_add = check_sub.add_parser("add")
    check_add.add_argument("task_id")
    check_add.add_argument("--name", required=True)
    check_add.add_argument("--kind", required=True)
    check_add.add_argument("--command", required=True, help="argv string parsed without a shell")
    check_add.add_argument("--timeout", type=int, default=300)
    check_add.add_argument("--cwd")
    check_add.add_argument(
        "--env", action="append", default=[], metavar="KEY=VALUE",
        help="explicit environment override for the check",
    )
    check_add.add_argument("--expected", choices=("pass", "fail", "record"), default="pass")
    check_add.add_argument("--optional", action="store_true")
    check_add.set_defaults(handler="check_add")
    check_list = check_sub.add_parser("list")
    check_list.add_argument("task_id")
    check_list.set_defaults(handler="check_list")
    check_run = check_sub.add_parser("run")
    check_run.add_argument("task_id")
    check_run.add_argument("--name", required=True)
    check_run.add_argument("--identity", required=True)
    check_run.add_argument("--owner", required=True)
    check_run.add_argument("--worktree")
    check_run.add_argument(
        "--env", action="append", default=[], metavar="KEY=VALUE",
        help="per-run environment override; hashed in the check receipt",
    )
    check_run.set_defaults(handler="check_run")
    check_show = check_sub.add_parser("show")
    check_show.add_argument("check_id")
    check_show.set_defaults(handler="check_show")
    check_classify = check_sub.add_parser("classify")
    check_classify.add_argument("check_id")
    check_classify.add_argument(
        "--classification", required=True, choices=("target_failure", "bootstrap")
    )
    check_classify.add_argument("--rationale", required=True)
    check_classify.add_argument("--source", default="operator")
    check_classify.add_argument("--identity", default="operator")
    check_classify.set_defaults(handler="check_classify")
    check_pair = check_sub.add_parser("pair")
    check_pair.add_argument("task_id")
    check_pair.add_argument("--baseline", required=True)
    check_pair.add_argument("--result", required=True)
    check_pair.add_argument(
        "--kind", choices=("bug", "perf"), default="bug"
    )
    check_pair.add_argument("--by", required=True)
    check_pair.add_argument("--rationale")
    check_pair.set_defaults(handler="check_pair")
    check_pair_list = check_sub.add_parser("pairs")
    check_pair_list.add_argument("task_id")
    check_pair_list.set_defaults(handler="check_pair_list")

    verify = sub.add_parser("verify", help="evaluate publication/verification gates")
    verify.add_argument("task_id")
    verify.add_argument("--identity", required=True)
    verify.add_argument("--refresh", action="store_true")
    verify.add_argument("--query")
    verify.set_defaults(handler="verify")

    review = sub.add_parser("review", help="record review decisions and review items")
    review_sub = review.add_subparsers(dest="review_command", required=True)
    review_record = review_sub.add_parser("record")
    review_record.add_argument("task_id")
    review_record.add_argument("--decision", required=True, choices=("approved", "changes_requested"))
    review_record.add_argument("--reviewer", required=True)
    review_record.add_argument("--fingerprint")
    review_record.add_argument("--summary")
    review_record.set_defaults(handler="review_record")
    review_list = review_sub.add_parser("list")
    review_list.add_argument("task_id")
    review_list.set_defaults(handler="review_list")
    review_item = review_sub.add_parser("item")
    review_item_sub = review_item.add_subparsers(dest="item_command", required=True)
    item_list = review_item_sub.add_parser("list")
    item_list.add_argument("task_id")
    item_list.set_defaults(handler="review_item_list")
    item_mark = review_item_sub.add_parser("mark")
    item_mark.add_argument("item_id")
    item_mark.add_argument("--state", required=True, choices=("open", "code_addressed", "reply_pending", "upstream_resolved"))
    item_mark.set_defaults(handler="review_item_mark")

    worker_parser = sub.add_parser("worker", help="run/resume/control OpenCode workers")
    worker_sub = worker_parser.add_subparsers(dest="worker_command", required=True)
    for command in ("run", "resume"):
        item = worker_sub.add_parser(command)
        item.add_argument("task_id")
        item.add_argument("--identity", required=True)
        item.add_argument("--owner", required=True)
        item.add_argument("--worktree")
        item.add_argument("--mode", choices=("implement", "investigate"), default="implement")
        item.add_argument("--model", default="opencode-go/deepseek-v4.1-flash")
        item.add_argument("--agent", default="build")
        item.add_argument("--timeout", type=float, default=1800.0)
        item.add_argument("--plan")
        item.add_argument("--session")
        item.add_argument("--trusted-host", action="store_true")
        item.add_argument("--isolation-command", nargs="+")
        item.set_defaults(handler="worker_run" if command == "run" else "worker_resume")
    worker_tick = worker_sub.add_parser("tick")
    worker_tick.add_argument("--identity", required=True)
    worker_tick.add_argument("--owner", required=True)
    worker_tick.add_argument("--mode", choices=("implement", "investigate"), default="implement")
    worker_tick.add_argument("--model", default="opencode-go/deepseek-v4.1-flash")
    worker_tick.add_argument("--agent", default="build")
    worker_tick.add_argument("--timeout", type=float, default=1800.0)
    worker_tick.add_argument("--trusted-host", action="store_true")
    worker_tick.add_argument("--isolation-command", nargs="+")
    worker_tick.set_defaults(handler="worker_tick")
    worker_stop = worker_sub.add_parser("stop")
    worker_stop.add_argument("task_id")
    worker_stop.add_argument("--reason", default="stopped by user")
    worker_stop.add_argument("--confirm-process-identity", action="store_true")
    worker_stop.set_defaults(handler="worker_stop")

    queue_parser = sub.add_parser("queue", help="run one queue tick without a daemon")
    queue_sub = queue_parser.add_subparsers(dest="queue_command", required=True)
    queue_tick = queue_sub.add_parser("tick")
    queue_tick.add_argument("--identity", required=True)
    queue_tick.add_argument("--owner", required=True)
    queue_tick.add_argument("--mode", choices=("implement", "investigate"), default="implement")
    queue_tick.add_argument("--model", default="opencode-go/deepseek-v4.1-flash")
    queue_tick.add_argument("--agent", default="build")
    queue_tick.add_argument("--timeout", type=float, default=1800.0)
    queue_tick.add_argument("--trusted-host", action="store_true")
    queue_tick.add_argument("--isolation-command", nargs="+")
    queue_tick.set_defaults(handler="worker_tick")

    commit_parser = sub.add_parser("commit", help="scoped commit with explicit file paths")
    commit_parser.add_argument("task_id")
    commit_parser.add_argument("--identity", required=True)
    commit_parser.add_argument("--owner", required=True)
    commit_parser.add_argument("--worktree")
    commit_parser.add_argument("--message", required=True)
    commit_parser.add_argument("--path", action="append", dest="paths", default=None)
    commit_parser.add_argument("--paths", nargs="+", dest="path_batch", default=None)
    commit_parser.set_defaults(handler="commit_scoped")

    deliver = sub.add_parser("deliver", help="authorized commit/push/PR publication")
    deliver.add_argument("task_id")
    deliver.add_argument("--identity", required=True)
    deliver.add_argument("--owner", required=True)
    deliver.add_argument("--worktree")
    deliver.add_argument("--branch")
    deliver.add_argument("--base")
    deliver.add_argument("--title")
    deliver.add_argument("--body")
    deliver.add_argument("--body-file")
    deliver.add_argument("--no-push", action="store_true")
    deliver.add_argument("--no-pr", action="store_true")
    deliver.add_argument("--commit", action="store_true")
    deliver.add_argument("--commit-message")
    deliver.add_argument(
        "--path", "--file", action="append", dest="paths", default=None,
        metavar="FILE", help="explicit file to commit; repeat for multiple files",
    )
    deliver.add_argument(
        "--paths", nargs="+", dest="path_batch", default=None, metavar="FILE",
        help="explicit files to commit (space-separated)",
    )
    deliver.add_argument("--expected-remote-sha")
    deliver.add_argument("--dry-run", action="store_true")
    deliver.add_argument("--no-refresh", action="store_true")
    deliver.add_argument("--draft", action="store_true")
    deliver.add_argument("--head-owner")
    deliver.add_argument("--remote", default="origin")
    deliver.set_defaults(handler="deliver")

    status = sub.add_parser("status", help="show task status")
    status.add_argument("task_id")
    status.set_defaults(handler="status")

    comment = sub.add_parser("comment", help="post an idempotent PR comment")
    comment.add_argument("task_id")
    comment.add_argument("--identity", required=True)
    comment.add_argument("--pr", type=int, required=True)
    comment.add_argument("--body")
    comment.add_argument("--body-file")
    comment.add_argument("--fingerprint")
    comment.set_defaults(handler="comment")

    sync = sub.add_parser("sync", help="on-demand PR/CI/review sync")
    sync.add_argument("task_id")
    sync.add_argument("--pr", type=int)
    sync.add_argument("--owner", default="cli:local")
    sync.add_argument("--dry-run", action="store_true")
    sync.set_defaults(handler="sync")

    monitor = sub.add_parser("monitor", help="release monitor ownership")
    monitor_sub = monitor.add_subparsers(dest="monitor_command", required=True)
    monitor_release = monitor_sub.add_parser("release")
    monitor_release.add_argument("scope")
    monitor_release.add_argument("--owner", required=True)
    monitor_release.set_defaults(handler="monitor_release")

    resume = sub.add_parser("resume", help="resume without rewriting workspace")
    resume.add_argument("task_id")
    resume.add_argument("--next-action")
    resume.add_argument("--refresh", action="store_true")
    resume.add_argument("--no-refresh", action="store_true")
    resume.add_argument("--query")
    resume.set_defaults(handler="resume")

    pause = sub.add_parser("pause", help="pause without touching user files")
    pause.add_argument("task_id")
    pause.add_argument("--reason", default="paused by user")
    pause.set_defaults(handler="pause")

    cancel = sub.add_parser("cancel", help="withdraw the contribution without touching files")
    cancel.add_argument("task_id")
    cancel.add_argument("--reason", required=True)
    cancel.set_defaults(handler="cancel")

    archive = sub.add_parser("archive", help="archive with an explicit terminal outcome")
    archive.add_argument("task_id")
    archive.add_argument("--outcome", required=True, choices=("merged", "closed_unmerged", "duplicate", "unsuitable", "withdrawn"))
    archive.set_defaults(handler="archive")

    export = sub.add_parser("export", help="export a redacted report")
    export.add_argument("task_id")
    export.add_argument("--format", choices=("markdown", "json"), default="markdown")
    export.add_argument("--output")
    export.set_defaults(handler="export")

    grants = sub.add_parser("grants", help="manage scoped grants")
    grants_sub = grants.add_subparsers(dest="grants_command", required=True)
    grant_create = grants_sub.add_parser("create")
    grant_create.add_argument("--identity", required=True)
    grant_create.add_argument("--repository-id", required=True)
    grant_create.add_argument("--actions", nargs="+", required=True)
    grant_create.add_argument("--task")
    grant_create.add_argument("--plan")
    grant_create.add_argument("--fingerprint")
    grant_create.add_argument("--expires")
    grant_create.add_argument("--target-json")
    grant_create.set_defaults(handler="grant_create")
    grant_list = grants_sub.add_parser("list")
    grant_list.add_argument("--task")
    grant_list.set_defaults(handler="grant_list")
    grant_revoke = grants_sub.add_parser("revoke")
    grant_revoke.add_argument("grant_id")
    grant_revoke.set_defaults(handler="grant_revoke")

    operations = sub.add_parser("operations", help="inspect/reconcile durable operations")
    operations_sub = operations.add_subparsers(dest="operations_command", required=True)
    ops_list = operations_sub.add_parser("list")
    ops_list.add_argument("--task")
    ops_list.set_defaults(handler="operations_list")
    ops_reconcile = operations_sub.add_parser("reconcile")
    ops_reconcile.add_argument("operation_id")
    ops_reconcile.add_argument("--identity", required=True)
    ops_reconcile.add_argument("--resolution", required=True)
    ops_reconcile.add_argument("--receipt", required=True, help="JSON object")
    ops_reconcile.set_defaults(handler="operations_reconcile")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    extracted_json = False
    extracted_state = None
    cleaned: list[str] = []
    index = 0
    while index < len(raw):
        token = raw[index]
        if token == "--json":
            extracted_json = True
            index += 1
            continue
        if token in ("--state-dir", "--home"):
            if index + 1 >= len(raw):
                return _failure(ValidationError(f"{token} requires a value"), extracted_json)
            extracted_state = raw[index + 1]
            index += 2
            continue
        if token.startswith("--state-dir=") or token.startswith("--home="):
            extracted_state = token.split("=", 1)[1]
            index += 1
            continue
        cleaned.append(token)
        index += 1
    args = _parser().parse_args(cleaned)
    if extracted_json:
        args.json = True
    if extracted_state is not None:
        args.state_dir = extracted_state
    if args.command == "version":
        if args.json:
            print(json.dumps({"version": __version__}))
        else:
            print(__version__)
        return 0
    if args.handler == "restore":
        try:
            paths = restore_backup(args.backup, args.target)
        except Exception as exc:
            return _failure(exc, args.json)
        _print({"restored": str(paths.root)}, args.json)
        return 0
    try:
        from .cli_actions import dispatch

        read_only_commands = {"doctor", "backup", "export", "status"}
        should_recover = (
            args.command not in read_only_commands
            and not getattr(args, "dry_run", False)
        )
        with Core.open(args.state_dir, recover_on_open=should_recover) as core:
            runner = SubprocessRunner()
            gh = GhClient(runner)
            result = dispatch(core, args, runner=runner, gh=gh)
        if isinstance(result, str):
            print(result, end="" if result.endswith("\n") else "\n")
        else:
            _print(result, args.json)
        return 0
    except Exception as exc:
        return _failure(exc, args.json)


def _print(data, json_mode: bool) -> None:
    if json_mode or not isinstance(data, str):
        print(json.dumps(data, indent=2, sort_keys=True, default=str))
    else:
        print(data)


def _failure(exc: Exception, json_mode: bool) -> int:
    message = str(exc) or exc.__class__.__name__
    if json_mode:
        print(json.dumps({"ok": False, "error": message, "type": exc.__class__.__name__}, sort_keys=True))
    else:
        print(f"error: {message}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
