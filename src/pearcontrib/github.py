"""GitHub adapter over injectable argv-based command execution.

No method is invoked by simply constructing the client. Reads return explicit
completeness metadata; callers must not treat a truncated page as complete.
Writes are callable only through explicit broker methods.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .errors import PearContribError
from .subprocess_runner import CommandRunner, CommandResult


class GithubError(PearContribError):
    """GitHub command failed or returned unusable data."""


SEARCH_RESULT_CAP = 1000


@dataclass(frozen=True)
class Page:
    items: list[dict]
    page_count: int
    item_count: int
    complete: bool
    truncated: bool
    unknown_reason: str | None
    total_count: int | None = None
    incomplete_results: bool = False
    result_cap: int | None = None

    def as_dict(self) -> dict:
        return {
            "page_count": self.page_count,
            "item_count": self.item_count,
            "complete": self.complete,
            "truncated": self.truncated,
            "unknown_reason": self.unknown_reason,
            "total_count": self.total_count,
            "incomplete_results": self.incomplete_results,
            "result_cap": self.result_cap,
        }


class GhClient:
    def __init__(
        self,
        runner: CommandRunner,
        *,
        cwd: str | Path | None = None,
        timeout: float = 60.0,
        max_pages: int = 10,
        per_page: int = 100,
    ) -> None:
        self.runner = runner
        self.cwd = str(cwd or os.getcwd())
        self.timeout = timeout
        self.max_pages = max_pages
        self.per_page = per_page

    def _run(self, args: list[str], *, cwd: str | Path | None = None) -> CommandResult:
        return self.runner.run(
            ["gh", *args],
            cwd=str(cwd or self.cwd),
            timeout=self.timeout,
        )

    def _json(self, args: list[str], *, allow_empty: bool = False) -> Any:
        result = self._run(args)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:1500]
            raise GithubError(
                f"gh {' '.join(args)} failed ({result.returncode}): {detail}"
            )
        text = result.stdout.strip()
        if not text:
            if allow_empty:
                return None
            raise GithubError(f"gh {' '.join(args)} returned empty JSON")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise GithubError(f"gh returned invalid JSON: {exc}") from exc

    def available(self) -> tuple[bool, str | None]:
        try:
            result = self._run(["--version"])
        except (PearContribError, OSError) as exc:
            return False, str(exc)
        if result.returncode != 0:
            return False, (result.stderr or result.stdout).strip() or "gh is unavailable"
        return True, None

    def auth_status(self) -> dict:
        available, reason = self.available()
        if not available:
            return {"available": False, "authenticated": False, "blocker": reason}
        result = self._run(["auth", "status"])
        authenticated = result.returncode == 0
        return {
            "available": True,
            "authenticated": authenticated,
            "blocker": None if authenticated else (result.stderr or result.stdout).strip()[:1000],
        }

    def current_login(self) -> str:
        data = self._json(["api", "user"])
        login = data.get("login") if isinstance(data, dict) else None
        if not login:
            raise GithubError("gh api user did not return a login")
        return str(login)

    def repo_metadata(self, owner: str, name: str) -> dict:
        return self._json(
            [
                "repo",
                "view",
                f"{owner}/{name}",
                "--json",
                "id,nameWithOwner,name,owner,defaultBranchRef,isFork,parent,url,viewerPermission",
            ]
        )

    def _api_path(self, path: str, page: int | None = None) -> str:
        separator = "&" if "?" in path else "?"
        if page is None:
            return path
        return f"{path}{separator}per_page={self.per_page}&page={page}"

    @staticmethod
    def _endpoint_kind(path: str) -> str:
        base = path.split("?", 1)[0]
        if base == "search/issues":
            return "search"
        if base.endswith("/check-runs"):
            return "check-runs"
        return "array"

    def _extract_page(self, data: Any, path: str) -> tuple[list[dict], int | None, bool]:
        """Extract items and wrapper metadata for one concrete endpoint.

        GitHub is not uniform: collection endpoints return bare arrays while
        search and check-runs return objects. Guessing or treating a malformed
        envelope as an empty page would turn a real failure into false success.
        """
        kind = self._endpoint_kind(path)
        total_count: int | None = None
        incomplete_results = False
        if kind == "array":
            if not isinstance(data, list):
                shape = type(data).__name__
                keys = sorted(data)[:8] if isinstance(data, dict) else None
                raise GithubError(
                    f"GitHub collection endpoint {path!r} returned {shape}; "
                    f"expected a JSON array (object keys: {keys})"
                )
            raw_items = data
        elif kind == "search":
            if not isinstance(data, dict):
                raise GithubError(
                    f"GitHub search endpoint {path!r} returned "
                    f"{type(data).__name__}; expected an object with an 'items' array"
                )
            if "items" not in data:
                raise GithubError(
                    f"GitHub search response for {path!r} is missing 'items' "
                    f"(keys: {sorted(data)[:8]})"
                )
            raw_items = data["items"]
            if not isinstance(raw_items, list):
                raise GithubError(
                    f"GitHub search response 'items' for {path!r} is "
                    f"{type(raw_items).__name__}, expected an array"
                )
            value = data.get("total_count")
            if value is not None:
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    raise GithubError(
                        f"GitHub search response 'total_count' for {path!r} is invalid: {value!r}"
                    )
                total_count = value
            value = data.get("incomplete_results", False)
            if not isinstance(value, bool):
                raise GithubError(
                    f"GitHub search response 'incomplete_results' for {path!r} is invalid: {value!r}"
                )
            incomplete_results = value
        else:
            if not isinstance(data, dict):
                raise GithubError(
                    f"GitHub check-runs endpoint {path!r} returned "
                    f"{type(data).__name__}; expected an object with a 'check_runs' array"
                )
            if "check_runs" not in data:
                raise GithubError(
                    f"GitHub check-runs response for {path!r} is missing 'check_runs' "
                    f"(keys: {sorted(data)[:8]})"
                )
            raw_items = data["check_runs"]
            if not isinstance(raw_items, list):
                raise GithubError(
                    f"GitHub check-runs response 'check_runs' for {path!r} is "
                    f"{type(raw_items).__name__}, expected an array"
                )
            value = data.get("total_count")
            if value is not None:
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    raise GithubError(
                        f"GitHub check-runs response 'total_count' for {path!r} is invalid: {value!r}"
                    )
                total_count = value
        items: list[dict] = []
        for index, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise GithubError(
                    f"GitHub endpoint {path!r} item {index} is "
                    f"{type(item).__name__}, expected an object"
                )
            items.append(item)
        return items, total_count, incomplete_results

    def paginate(self, path: str, *, max_pages: int | None = None) -> Page:
        """Fetch every observable page while preserving wrapper metadata.

        Search is capped by GitHub at 1000 results. A short search page does not
        prove completeness when ``incomplete_results`` is set, so that flag is
        always surfaced rather than rounded up into success.
        """
        limit = max_pages if max_pages is not None else self.max_pages
        if limit <= 0:
            raise GithubError(f"pagination page limit must be positive, got {limit}")
        if self.per_page <= 0:
            raise GithubError(f"pagination per_page must be positive, got {self.per_page}")
        kind = self._endpoint_kind(path)
        result_cap = SEARCH_RESULT_CAP if kind == "search" else None
        if result_cap is not None:
            cap_pages = (result_cap + self.per_page - 1) // self.per_page
            limit = min(limit, cap_pages)
        items: list[dict] = []
        pages = 0
        complete = False
        total_count: int | None = None
        incomplete_results = False
        reasons: list[str] = []
        while pages < limit:
            pages += 1
            data = self._json(["api", self._api_path(path, pages)])
            page_items, page_total, page_incomplete = self._extract_page(data, path)
            items.extend(page_items)
            if page_total is not None:
                total_count = page_total
            incomplete_results = incomplete_results or page_incomplete
            short_page = len(page_items) < self.per_page
            expected_total = total_count
            if kind == "search":
                known_total = (
                    min(expected_total, result_cap)
                    if expected_total is not None
                    else None
                )
                if known_total is not None and len(items) >= known_total:
                    complete = True
                    break
                if short_page:
                    if page_incomplete:
                        break
                    if known_total is not None and len(items) < known_total:
                        reasons.append(
                            "search returned a short page before total_count was reached"
                        )
                    else:
                        complete = True
                    break
            else:
                if expected_total is not None and len(items) >= expected_total:
                    complete = True
                    break
                if short_page:
                    if expected_total is not None and len(items) < expected_total:
                        reasons.append(
                            f"{kind} endpoint returned a short page before total_count was reached"
                        )
                    else:
                        complete = True
                    break
        if incomplete_results:
            complete = False
            reasons.append("GitHub reported incomplete search results")
        if result_cap is not None and len(items) >= result_cap and total_count is not None:
            if total_count > result_cap:
                complete = False
                reasons.append(
                    f"GitHub search {result_cap}-result cap reached; results are truncated"
                )
        if not complete and pages >= limit:
            if result_cap is not None and len(items) >= result_cap:
                if total_count is None or total_count > result_cap:
                    reasons.append(
                        f"GitHub search {result_cap}-result cap reached after {pages} pages"
                    )
            else:
                reasons.append(f"pagination limit reached after {pages} pages")
        # Preserve order while removing duplicate explanations.
        unknown_reason = "; ".join(dict.fromkeys(reasons)) or None
        return Page(
            items=items,
            page_count=pages,
            item_count=len(items),
            complete=complete,
            truncated=not complete,
            unknown_reason=unknown_reason,
            total_count=total_count,
            incomplete_results=incomplete_results,
            result_cap=result_cap,
        )

    def fetch_file(self, owner: str, name: str, path: str, ref: str) -> dict:
        result = self._run(
            ["api", f"repos/{quote(owner)}/{quote(name)}/contents/{path}?ref={quote(ref)}"]
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            if "404" in detail or "Not Found" in detail:
                return {"path": path, "found": False}
            raise GithubError(
                f"gh api contents/{path} failed ({result.returncode}): {detail[:1000]}"
            )
        text = result.stdout.strip()
        data = json.loads(text) if text else None
        if not data:
            return {"path": path, "found": False}
        content = None
        if isinstance(data, dict) and data.get("encoding") == "base64" and data.get("content"):
            import base64

            try:
                content = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
            except (ValueError, TypeError):
                content = None
        return {
            "path": path,
            "found": True,
            "sha": data.get("sha"),
            "size": data.get("size"),
            "content": content,
            "truncated": len(content or "") > 20000,
        }

    def repo_policy(self, owner: str, name: str, ref: str) -> dict:
        paths = (
            "CONTRIBUTING.md",
            ".github/CONTRIBUTING.md",
            "CODE_OF_CONDUCT.md",
            ".github/PULL_REQUEST_TEMPLATE.md",
            ".github/pull_request_template.md",
            "README.md",
        )
        files = []
        for path in paths:
            try:
                files.append(self.fetch_file(owner, name, path, ref))
            except GithubError as exc:
                files.append({"path": path, "found": False, "unknown": str(exc)})
        return {"ref": ref, "files": files}

    def issue_thread(self, owner: str, name: str, number: int) -> dict:
        issue = self._json(["api", f"repos/{owner}/{name}/issues/{number}"])
        comments = self.paginate(f"repos/{owner}/{name}/issues/{number}/comments")
        timeline = self.paginate(f"repos/{owner}/{name}/issues/{number}/timeline")
        associated = []
        for event in timeline.items:
            source = event.get("source") or {}
            issue_source = source.get("issue") if isinstance(source, dict) else None
            if isinstance(issue_source, dict) and issue_source.get("pull_request"):
                associated.append(
                    {
                        "number": issue_source.get("number"),
                        "title": issue_source.get("title"),
                        "state": issue_source.get("state"),
                        "url": issue_source.get("html_url"),
                    }
                )
        complete = comments.complete and timeline.complete
        unknown = comments.unknown_reason or timeline.unknown_reason
        return {
            "issue": issue,
            "comments": comments.items,
            "timeline": timeline.items,
            "associated_pull_requests": associated,
            "comments_page": comments.as_dict(),
            "timeline_page": timeline.as_dict(),
            "complete": complete,
            "unknown_reason": unknown,
        }

    def search_pull_requests(
        self,
        owner: str,
        name: str,
        query: str,
        *,
        state: str = "all",
        max_pages: int | None = None,
    ) -> dict:
        terms = [f"repo:{owner}/{name}", "is:pr"]
        if state == "open":
            terms.append("is:open")
        elif state == "closed":
            terms.append("is:closed")
        elif state == "merged":
            terms.append("is:merged")
        elif state != "all":
            raise GithubError(f"invalid PR search state: {state}")
        if query.strip():
            terms.append(query.strip())
        q = quote(" ".join(terms))
        path = f"search/issues?q={q}&sort=updated&order=desc"
        page = self.paginate(path, max_pages=max_pages)
        results = []
        for item in page.items:
            pull = item.get("pull_request") or {}
            results.append(
                {
                    "number": item.get("number"),
                    "title": item.get("title"),
                    "state": "merged" if pull.get("merged_at") else item.get("state"),
                    "url": item.get("html_url"),
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                    "closed_at": item.get("closed_at"),
                    "body": item.get("body"),
                }
            )
        return {
            "query": q,
            "results": results,
            "page_count": page.page_count,
            "item_count": len(results),
            "complete": page.complete,
            "truncated": page.truncated,
            "unknown_reason": page.unknown_reason,
            "total_count": page.total_count,
            "incomplete_results": page.incomplete_results,
            "result_cap": page.result_cap,
        }

    def search_issues(
        self,
        owner: str,
        name: str,
        query: str,
        *,
        state: str = "open",
        max_pages: int | None = None,
    ) -> dict:
        terms = [f"repo:{owner}/{name}", "is:issue"]
        if state == "open":
            terms.append("is:open")
        elif state == "closed":
            terms.append("is:closed")
        elif state != "all":
            raise GithubError(f"invalid issue search state: {state}")
        if query.strip():
            terms.append(query.strip())
        q = quote(" ".join(terms))
        page = self.paginate(
            f"search/issues?q={q}&sort=updated&order=desc", max_pages=max_pages
        )
        results = []
        for item in page.items:
            results.append(
                {
                    "number": item.get("number"),
                    "title": item.get("title"),
                    "state": item.get("state"),
                    "url": item.get("html_url"),
                    "body": item.get("body"),
                    "labels": [
                        label.get("name")
                        for label in item.get("labels", [])
                        if isinstance(label, dict)
                    ],
                    "assignees": [
                        user.get("login")
                        for user in item.get("assignees", [])
                        if isinstance(user, dict)
                    ],
                    "comments": item.get("comments"),
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                }
            )
        return {
            "query": q,
            "results": results,
            "page_count": page.page_count,
            "item_count": len(results),
            "complete": page.complete,
            "truncated": page.truncated,
            "unknown_reason": page.unknown_reason,
            "total_count": page.total_count,
            "incomplete_results": page.incomplete_results,
            "result_cap": page.result_cap,
        }

    def check_runs(self, owner: str, name: str, sha: str) -> Page:
        path = f"repos/{owner}/{name}/commits/{sha}/check-runs"
        return self.paginate(path)

    def pr_state(self, owner: str, name: str, number: int) -> dict:
        pr = self._json(["api", f"repos/{owner}/{name}/pulls/{number}"])
        head_sha = (pr.get("head") or {}).get("sha")
        reviews = self.paginate(f"repos/{owner}/{name}/pulls/{number}/reviews")
        comments = self.paginate(f"repos/{owner}/{name}/issues/{number}/comments")
        review_comments = self.paginate(f"repos/{owner}/{name}/pulls/{number}/comments")
        statuses = self.paginate(
            f"repos/{owner}/{name}/commits/{head_sha}/statuses"
        ) if head_sha else Page([], 0, 0, True, False, None)
        checks = (
            self.check_runs(owner, name, head_sha)
            if head_sha
            else Page([], 0, 0, True, False, None)
        )
        requested = self._json(
            ["api", f"repos/{owner}/{name}/pulls/{number}/requested_reviewers"],
            allow_empty=True,
        ) or {}
        complete = all(
            page.complete for page in (reviews, comments, review_comments, statuses, checks)
        )
        unknown = next(
            (
                page.unknown_reason
                for page in (reviews, comments, review_comments, statuses, checks)
                if page.unknown_reason
            ),
            None,
        )
        return {
            "pull_request": pr,
            "head_sha": head_sha,
            "reviews": reviews.items,
            "comments": comments.items,
            "review_comments": review_comments.items,
            "statuses": statuses.items,
            "check_runs": checks.items,
            "requested_reviewers": requested.get("users", []),
            "requested_teams": requested.get("teams", []),
            "complete": complete,
            "unknown_reason": unknown,
            "pages": {
                "reviews": reviews.as_dict(),
                "comments": comments.as_dict(),
                "review_comments": review_comments.as_dict(),
                "statuses": statuses.as_dict(),
                "check_runs": checks.as_dict(),
            },
        }

    def find_pr_by_head(
        self,
        owner: str,
        name: str,
        branch: str,
        head_owner: str | None = None,
        *,
        any_owner: bool = False,
    ) -> dict:
        expected_owner = head_owner or owner
        data = self._json(
            [
                "pr",
                "list",
                "--repo",
                f"{owner}/{name}",
                "--head",
                branch,
                "--state",
                "all",
                "--limit",
                "100",
                "--json",
                "number,url,title,state,body,headRefName,headRefOid,headRepository,headRepositoryOwner,baseRefName,isDraft,mergedAt",
            ]
        )
        matches = []
        for item in data or []:
            repo_owner = item.get("headRepositoryOwner") or {}
            if not any_owner and repo_owner.get("login") != expected_owner:
                continue
            matches.append(item)
        return {
            "matches": matches,
            "complete": len(data or []) < 100,
            "truncated": len(data or []) >= 100,
        }

    def _body_file(self, body: str) -> str:
        handle = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", prefix="pearcontrib-body-", suffix=".md", delete=False
        )
        try:
            handle.write(body)
            handle.flush()
            os.chmod(handle.name, 0o600)
        finally:
            handle.close()
        return handle.name

    def create_pull_request(
        self,
        *,
        owner: str,
        name: str,
        head: str,
        base: str,
        title: str,
        body: str,
        cwd: str | Path | None = None,
        draft: bool = False,
    ) -> dict:
        body_file = self._body_file(body)
        command = [
            "pr",
            "create",
            "--repo",
            f"{owner}/{name}",
            "--head",
            head,
            "--base",
            base,
            "--title",
            title,
            "--body-file",
            body_file,
        ]
        if draft:
            command.append("--draft")
        try:
            result = self._run(command, cwd=cwd)
        finally:
            try:
                os.unlink(body_file)
            except OSError:
                pass
        if result.returncode != 0:
            raise GithubError(
                f"gh pr create failed ({result.returncode}): "
                f"{(result.stderr or result.stdout).strip()[:1500]}"
            )
        return {"url": result.stdout.strip(), "output": result.stdout.strip()}

    def comment_on_pr(
        self,
        *,
        owner: str,
        name: str,
        number: int,
        body: str,
        cwd: str | Path | None = None,
    ) -> dict:
        body_file = self._body_file(body)
        try:
            result = self._run(
                [
                    "pr",
                    "comment",
                    str(number),
                    "--repo",
                    f"{owner}/{name}",
                    "--body-file",
                    body_file,
                ],
                cwd=cwd,
            )
        finally:
            try:
                os.unlink(body_file)
            except OSError:
                pass
        if result.returncode != 0:
            raise GithubError(
                f"gh pr comment failed ({result.returncode}): "
                f"{(result.stderr or result.stdout).strip()[:1500]}"
            )
        return {"output": result.stdout.strip()}

    def create_fork(self, owner: str, name: str) -> dict:
        data = self._json(
            ["api", "--method", "POST", f"repos/{owner}/{name}/forks"]
        )
        return data or {}

    def pr_comments(self, owner: str, name: str, number: int) -> Page:
        return self.paginate(f"repos/{owner}/{name}/issues/{number}/comments")
