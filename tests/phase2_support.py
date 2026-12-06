"""Phase-2 test fixtures: real git repos and a scripted fake gh runner."""

from __future__ import annotations

import base64
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import parse_qs, urlparse

from pearcontrib.subprocess_runner import CommandResult, SubprocessRunner


def _result(argv, cwd, returncode=0, stdout="", stderr="", timed_out=False):
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    return CommandResult(
        argv=tuple(argv),
        cwd=str(cwd),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        started_at=now,
        ended_at=now,
        duration_seconds=0.0,
    )


class FakeGh:
    def __init__(self, *, login="alice", owner="acme", name="widget"):
        self.login = login
        self.owner = owner
        self.name = name
        self.repo_id = "1001"
        self.default_branch = "main"
        self.issue = {
            "number": 1,
            "title": "Fix widget crash",
            "body": "Widget crashes on startup",
            "state": "open",
            "html_url": f"https://github.com/{owner}/{name}/issues/1",
            "labels": [{"name": "bug"}],
            "assignees": [],
            "user": {"login": "reporter"},
        }
        self.issue_comments = [{"id": 11, "body": "I can reproduce"}]
        self.timeline = [{"event": "labeled"}]
        self.pr_search_results: list[dict] = []
        self.issue_search_results: list[dict] = []
        self.search_incomplete_results = False
        self.search_envelope: dict | None = None
        self.check_runs_envelope: dict | None = None
        self.policy_files = {
            "CONTRIBUTING.md": "# Contributing\nRun tests.",
            "README.md": "# Widget",
        }
        self.prs: list[dict] = []
        self.pr_reviews: list[dict] = []
        self.pr_comments: list[dict] = []
        self.pr_review_comments: list[dict] = []
        self.check_runs: list[dict] = []
        self.statuses: list[dict] = []
        self.requested_reviewers: list[dict] = []
        self.create_behavior = "ok"
        self.create_calls = 0
        self.comment_calls = 0
        self.fork_calls = 0
        self.fork_full_name: str | None = None
        self.next_pr_number = 7

    def _repo_meta(self):
        return {
            "id": self.repo_id,
            "nameWithOwner": f"{self.owner}/{self.name}",
            "name": self.name,
            "owner": {"login": self.owner},
            "defaultBranchRef": {"name": self.default_branch},
            "isFork": False,
            "parent": None,
            "url": f"https://github.com/{self.owner}/{self.name}",
            "viewerPermission": "WRITE",
        }

    def _page(self, items, path):
        parsed = urlparse("https://x" + path)
        query = parse_qs(parsed.query)
        page = int(query.get("page", ["1"])[0])
        per_page = int(query.get("per_page", ["100"])[0])
        start = (page - 1) * per_page
        return items[start : start + per_page]

    def _pr_json(self, pr):
        return {
            "number": pr["number"],
            "url": pr["url"],
            "title": pr["title"],
            "state": pr["state"],
            "body": pr.get("body", ""),
            "headRefName": pr["headRefName"],
            "headRefOid": pr.get("headRefOid"),
            "headRepository": {"name": self.name},
            "headRepositoryOwner": {"login": pr.get("headOwner", self.owner)},
            "baseRefName": pr.get("baseRefName", self.default_branch),
            "isDraft": bool(pr.get("isDraft")),
            "mergedAt": pr.get("mergedAt"),
        }

    def run(self, argv: Sequence[str], *, cwd, timeout=60.0, env: Mapping[str, str] | None = None, input_text=None):
        args = list(argv)
        if args[0] != "gh":
            raise RuntimeError("FakeGh only handles gh commands")
        rest = args[1:]
        if rest == ["--version"]:
            return _result(args, cwd, stdout="gh version 2.0.0\n")
        if rest == ["auth", "status"]:
            return _result(args, cwd, stdout="Logged in\n")
        if rest == ["api", "user"]:
            return _result(args, cwd, stdout=json.dumps({"login": self.login}))
        if rest[:2] == ["repo", "view"]:
            return _result(args, cwd, stdout=json.dumps(self._repo_meta()))
        if rest[:2] == ["pr", "list"]:
            branch = rest[rest.index("--head") + 1]
            matches = [
                self._pr_json(pr)
                for pr in self.prs
                if pr["headRefName"] == branch
            ]
            return _result(args, cwd, stdout=json.dumps(matches))
        if rest[:2] == ["pr", "create"]:
            return self._create_pr(args, rest, cwd)
        if rest[:2] == ["pr", "comment"]:
            return self._comment(args, rest, cwd)
        if rest[0] == "api":
            path = rest[1]
            if len(rest) >= 4 and rest[1] == "--method":
                path = rest[3]
            return self._api(args, path, cwd)
        return _result(args, cwd, returncode=1, stderr=f"fake gh does not handle: {rest}")

    def _create_pr(self, argv, rest, cwd):
        self.create_calls += 1
        body_path = rest[rest.index("--body-file") + 1]
        body = Path(body_path).read_text(encoding="utf-8")
        head = rest[rest.index("--head") + 1]
        base = rest[rest.index("--base") + 1]
        title = rest[rest.index("--title") + 1]
        number = self.next_pr_number
        self.next_pr_number += 1
        pr = {
            "number": number,
            "url": f"https://github.com/{self.owner}/{self.name}/pull/{number}",
            "title": title,
            "state": "open",
            "body": body,
            "headRefName": head.split(":")[-1],
            "headRefOid": "e" * 40,
            "headOwner": head.split(":")[0] if ":" in head else self.owner,
            "baseRefName": base,
            "isDraft": "--draft" in rest,
        }
        self.prs.append(pr)
        if self.create_behavior == "timeout":
            return _result(
                argv, cwd, returncode=124, stderr="command timed out", timed_out=True
            )
        if self.create_behavior == "error":
            return _result(argv, cwd, returncode=1, stderr="remote rejected")
        return _result(argv, cwd, stdout=pr["url"])

    def _comment(self, argv, rest, cwd):
        self.comment_calls += 1
        body_path = rest[rest.index("--body-file") + 1]
        body = Path(body_path).read_text(encoding="utf-8")
        number = int(rest[2])
        self.pr_comments.append({"id": 1000 + self.comment_calls, "body": body, "url": ""})
        return _result(argv, cwd, stdout=f"commented on #{number}")

    def _api(self, argv, path, cwd):
        clean = path.split("?", 1)[0]
        if clean == "search/issues":
            query = parse_qs(urlparse("https://x/" + path).query).get("q", [""])[0]
            if "is:pr" not in query and "is:issue" not in query:
                return _result(argv, cwd, returncode=1, stderr="HTTP 422")
            if self.search_envelope is not None:
                return _result(argv, cwd, stdout=json.dumps(self.search_envelope))
            items = []
            if "is:issue" in query:
                for result in self.issue_search_results:
                    items.append(
                        {
                            "number": result.get("number"),
                            "title": result.get("title"),
                            "state": result.get("state", "open"),
                            "html_url": result.get("url"),
                            "created_at": result.get("created_at"),
                            "updated_at": result.get("updated_at"),
                            "closed_at": result.get("closed_at"),
                            "body": result.get("body"),
                            "labels": result.get("labels", []),
                            "assignees": result.get("assignees", []),
                            "comments": result.get("comments", 0),
                        }
                    )
            else:
                for result in self.pr_search_results:
                    items.append(
                        {
                            "number": result.get("number"),
                            "title": result.get("title"),
                            "state": result.get("state", "open"),
                            "html_url": result.get("url"),
                            "created_at": result.get("created_at"),
                            "updated_at": result.get("updated_at"),
                            "closed_at": result.get("closed_at"),
                            "body": result.get("body"),
                            "pull_request": {"merged_at": result.get("merged_at")},
                        }
                    )
            page = self._page(items, path)
            return _result(
                argv,
                cwd,
                stdout=json.dumps(
                    {
                        "total_count": len(items),
                        "incomplete_results": self.search_incomplete_results,
                        "items": page,
                    }
                ),
            )
        if clean.endswith("/forks"):
            self.fork_calls += 1
            # Accept both API path spellings: "repos/o/n/forks" and
            # "/repos/o/n/forks". Validate the upstream shape rather than
            # silently fabricating a nested owner/name.
            relative = clean.lstrip("/")
            if relative.startswith("repos/"):
                relative = relative[len("repos/"):]
            upstream = relative.rsplit("/forks", 1)[0]
            parts = upstream.split("/")
            if len(parts) != 2 or not all(parts):
                return _result(
                    argv, cwd, returncode=1, stderr=f"invalid fork upstream: {upstream}"
                )
            owner, name = parts
            return _result(
                argv,
                cwd,
                stdout=json.dumps(
                    {
                        "id": 2002,
                        "full_name": self.fork_full_name or f"{self.login}/{name}",
                        "name": name,
                        "owner": {"login": self.login},
                        "clone_url": f"https://example.invalid/{self.login}/{name}.git",
                        "ssh_url": f"git@example.invalid:{self.login}/{name}.git",
                        "html_url": f"https://example.invalid/{self.login}/{name}",
                    }
                ),
            )
        if "/contents/" in clean:
            file_path = clean.split("/contents/", 1)[1]
            if file_path in self.policy_files:
                data = {
                    "encoding": "base64",
                    "content": base64.b64encode(
                        self.policy_files[file_path].encode()
                    ).decode(),
                    "sha": "abc",
                    "size": len(self.policy_files[file_path]),
                }
                return _result(argv, cwd, stdout=json.dumps(data))
            return _result(argv, cwd, returncode=1, stderr="HTTP 404: Not Found")
        if clean.endswith("/timeline"):
            page = self._page(self.timeline, path)
            return _result(argv, cwd, stdout=json.dumps(page))
        if clean.endswith("/issues/1/comments") or "/issues/" in clean and clean.endswith("/comments"):
            page = self._page(self.issue_comments, path)
            return _result(argv, cwd, stdout=json.dumps(page))
        if clean.endswith("/issues/1"):
            return _result(argv, cwd, stdout=json.dumps(self.issue))
        if clean.endswith("/reviews"):
            return _result(argv, cwd, stdout=json.dumps(self._page(self.pr_reviews, path)))
        if clean.endswith("/pulls/") is False and clean.endswith("/comments") and "/pulls/" in clean:
            return _result(argv, cwd, stdout=json.dumps(self._page(self.pr_review_comments, path)))
        if clean.endswith("/statuses"):
            return _result(argv, cwd, stdout=json.dumps(self._page(self.statuses, path)))
        if clean.endswith("/check-runs"):
            if self.check_runs_envelope is not None:
                return _result(
                    argv, cwd, stdout=json.dumps(self.check_runs_envelope)
                )
            page = self._page(self.check_runs, path)
            return _result(
                argv,
                cwd,
                stdout=json.dumps(
                    {"total_count": len(self.check_runs), "check_runs": page}
                ),
            )
        if clean.endswith("/requested_reviewers"):
            return _result(
                argv,
                cwd,
                stdout=json.dumps(
                    {"users": self.requested_reviewers, "teams": []}
                ),
            )
        if "/pulls/" in clean:
            number = int(clean.split("/pulls/")[-1].split("/")[0])
            pr = next((item for item in self.prs if item["number"] == number), None)
            if pr is None:
                return _result(argv, cwd, returncode=1, stderr="HTTP 404")
            return _result(
                argv,
                cwd,
                stdout=json.dumps(
                    {
                        "number": pr["number"],
                        "state": pr["state"],
                        "merged_at": pr.get("mergedAt"),
                        "head": {"sha": pr.get("headRefOid")},
                        "base": {"ref": pr.get("baseRefName", self.default_branch)},
                        "html_url": pr["url"],
                    }
                ),
            )
        return _result(argv, cwd, returncode=1, stderr=f"HTTP 404: {clean}")


class Phase2Runner:
    """Real local commands for git/python, fake runner for gh."""

    def __init__(self, fake_gh: FakeGh):
        self.fake_gh = fake_gh
        self.real = SubprocessRunner()

    def run(self, argv, *, cwd, timeout=300.0, env=None, input_text=None, cancel_event=None, on_start=None):
        if argv and argv[0] == "gh":
            return self.fake_gh.run(
                argv, cwd=cwd, timeout=timeout, env=env, input_text=input_text
            )
        return self.real.run(
            argv,
            cwd=cwd,
            timeout=timeout,
            env=env,
            input_text=input_text,
            cancel_event=cancel_event,
            on_start=on_start,
        )


def run_git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr)
    return completed.stdout.strip()


def init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "-b", "main")
    run_git(path, "config", "user.name", "Test User")
    run_git(path, "config", "user.email", "test@example.invalid")
    (path / "README.md").write_text("# Widget\n", encoding="utf-8")
    (path / "code.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(path, "add", ".")
    run_git(path, "commit", "-m", "initial")
    return path
