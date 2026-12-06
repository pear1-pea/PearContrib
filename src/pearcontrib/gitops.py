"""Git workspace inspection, fingerprints, worktrees, commits, and safe pushes."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .errors import PearContribError, ValidationError
from .fingerprint import workspace_fingerprint
from .ids import canonical_json, sha256_text
from .subprocess_runner import CommandRunner, CommandResult, environment_fingerprint_payload


class GitError(PearContribError):
    """A git operation failed with actionable stderr."""


@dataclass(frozen=True)
class GitState:
    root: str
    head_sha: str | None
    branch: str | None
    detached: bool
    unborn: bool
    dirty: bool
    status_entries: tuple[dict, ...]
    tracked_diff_hash: str
    untracked_fingerprint: str
    environment_fingerprint: str
    fingerprint: str
    base_sha: str
    truncated: bool = False
    index_diff_hash: str = ""
    content_complete: bool = True

    def as_dict(self) -> dict:
        return {
            "root": self.root,
            "head_sha": self.head_sha,
            "branch": self.branch,
            "detached": self.detached,
            "unborn": self.unborn,
            "dirty": self.dirty,
            "status": list(self.status_entries),
            "tracked_diff_hash": self.tracked_diff_hash,
            "index_diff_hash": self.index_diff_hash,
            "untracked_fingerprint": self.untracked_fingerprint,
            "environment_fingerprint": self.environment_fingerprint,
            "fingerprint": self.fingerprint,
            "base_sha": self.base_sha,
            "content_complete": self.content_complete,
            "truncated": self.truncated,
        }


def run_git(
    runner: CommandRunner,
    cwd: str | Path,
    args: Sequence[str],
    *,
    timeout: float = 30.0,
) -> CommandResult:
    cwd_text = str(Path(cwd).expanduser().resolve())
    result = runner.run(["git", *args], cwd=cwd_text, timeout=timeout)
    return result


def git_or_raise(
    runner: CommandRunner,
    cwd: str | Path,
    args: Sequence[str],
    *,
    timeout: float = 30.0,
) -> CommandResult:
    result = run_git(runner, cwd, args, timeout=timeout)
    if result.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed ({result.returncode}): "
            f"{(result.stderr or result.stdout).strip()[:1000]}"
        )
    return result


def find_git_root(runner: CommandRunner, path: str | Path) -> str:
    result = run_git(runner, path, ["rev-parse", "--show-toplevel"])
    if result.returncode != 0:
        raise GitError(f"not a git worktree: {path}")
    return str(Path(result.stdout.strip()).resolve())


def _parse_status(raw: str) -> list[dict]:
    entries: list[dict] = []
    tokens = raw.split("\x00")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        if len(token) < 3:
            continue
        status = token[:2]
        path = token[3:]
        entry = {"status": status, "path": path}
        if status[0] in ("R", "C") and index < len(tokens):
            entry["source_path"] = path
            entry["path"] = tokens[index]
            index += 1
        entries.append(entry)
    return entries


def _hash_file(root: Path, relative: str) -> tuple[str, bool]:
    target = root / relative
    try:
        if target.is_symlink():
            return "link:" + os.readlink(target), False
        if not target.is_file():
            return "missing", True
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return "file:" + digest.hexdigest(), False
    except OSError:
        return "unreadable", True


def environment_fingerprint(environment: Mapping[str, str] | None = None, extra_keys: Sequence[str] = ()) -> str:
    if environment is None:
        values = os.environ
        keys = tuple(extra_keys)
    else:
        values = environment
        # An explicitly supplied execution environment is fully relevant; do
        # not silently ignore override keys just because they are not system
        # defaults.
        keys = tuple(set(extra_keys) | set(environment))
    payload = environment_fingerprint_payload(values, keys)
    return sha256_text(canonical_json(payload))


def _gitlink_paths(runner: CommandRunner, root: Path, *, timeout: float) -> set[str] | None:
    """Return tracked submodule paths, or None when the index cannot be read."""
    result = run_git(runner, root, ["ls-files", "--stage", "-z"], timeout=timeout)
    if result.returncode != 0 or result.truncated:
        return None
    paths: set[str] = set()
    for record in result.stdout.split("\x00"):
        if not record:
            continue
        metadata, separator, path = record.partition("\t")
        if not separator:
            continue
        if metadata.split(" ", 1)[0] == "160000":
            paths.add(path)
    return paths


def _submodule_content_incomplete(
    runner: CommandRunner, root: Path, entries: Sequence[dict], *, timeout: float
) -> bool:
    """Whether a submodule is modified in a way the superproject diff omits.

    Superproject diffs only carry submodule commit pointers. A dirty worktree,
    an uninitialised submodule, or a different checked-out commit cannot be
    represented by those pointers, so certification must be refused instead of
    hashing an incomplete view.
    """
    submodules = run_git(
        runner, root, ["submodule", "status", "--recursive"], timeout=timeout
    )
    if submodules.returncode != 0 or submodules.truncated:
        return True
    has_submodules = bool(submodules.stdout.strip()) or (root / ".gitmodules").is_file()
    if not has_submodules:
        return False
    links = _gitlink_paths(runner, root, timeout=timeout)
    if links is None:
        return True
    for line in submodules.stdout.splitlines():
        if line[:1] in ("-", "+", "U"):
            return True
    if links:
        for entry in entries:
            if entry["path"] in links and entry["status"] != "  ":
                return True
    return False


def capture_git_state(
    runner: CommandRunner,
    path: str | Path,
    *,
    base_sha: str | None = None,
    environment: Mapping[str, str] | None = None,
    environment_keys: Sequence[str] = (),
    timeout: float = 30.0,
) -> GitState:
    root = Path(find_git_root(runner, path))
    head_result = run_git(runner, root, ["rev-parse", "--verify", "HEAD"], timeout=timeout)
    head_sha = head_result.stdout.strip() if head_result.returncode == 0 else None
    unborn = head_sha is None
    branch_result = run_git(
        runner, root, ["symbolic-ref", "--quiet", "--short", "HEAD"], timeout=timeout
    )
    branch = branch_result.stdout.strip() if branch_result.returncode == 0 else None
    detached = not unborn and branch is None
    status_result = run_git(
        runner,
        root,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"],
        timeout=timeout,
    )
    if status_result.returncode != 0:
        raise GitError(f"git status failed: {status_result.stderr.strip()}")
    entries = _parse_status(status_result.stdout)
    dirty = bool(entries)
    # Capture the index separately from the final worktree view. The tracked
    # hash keeps its historical "worktree relative to HEAD" meaning (and also
    # covers staged content), while the index hash exposes the case where an
    # edit is staged and then reverted in the worktree.
    if head_sha is not None:
        index_diff = git_or_raise(
            runner,
            root,
            ["diff", "--binary", "--ignore-submodules=none", "--cached", "HEAD", "--"],
            timeout=timeout,
        )
        tracked_diff = git_or_raise(
            runner,
            root,
            ["diff", "--binary", "--ignore-submodules=none", "HEAD", "--"],
            timeout=timeout,
        )
        tracked_stdout = tracked_diff.stdout
        tracked_truncated = tracked_diff.truncated
    else:
        index_diff = git_or_raise(
            runner,
            root,
            ["diff", "--binary", "--ignore-submodules=none", "--cached", "--"],
            timeout=timeout,
        )
        worktree_diff = git_or_raise(
            runner,
            root,
            ["diff", "--binary", "--ignore-submodules=none", "--"],
            timeout=timeout,
        )
        tracked_stdout = index_diff.stdout + "\x00" + worktree_diff.stdout
        tracked_truncated = index_diff.truncated or worktree_diff.truncated
    untracked_parts: list[tuple[str, str]] = []
    truncated = status_result.truncated or index_diff.truncated or tracked_truncated
    for entry in entries:
        if entry["status"].strip() == "??":
            digest, failed = _hash_file(root, entry["path"])
            truncated = truncated or failed
            untracked_parts.append((entry["path"], digest))
    untracked_fingerprint = sha256_text(
        canonical_json(sorted(untracked_parts))
    )
    tracked_diff_hash = sha256_text(tracked_stdout)
    index_diff_hash = sha256_text(index_diff.stdout)
    submodule_incomplete = _submodule_content_incomplete(
        runner, root, entries, timeout=timeout
    )
    # Treat unrepresentable submodule state like truncated output: the caller
    # must not certify what it could not fully capture.
    truncated = truncated or submodule_incomplete
    content_complete = not truncated
    env_fp = environment_fingerprint(environment, environment_keys)
    resolved_base = base_sha or head_sha or "UNBORN"
    fingerprint = workspace_fingerprint(
        resolved_base,
        head_sha or "UNBORN",
        dirty,
        untracked_fingerprint,
        env_fp,
        tracked_diff_hash,
        index_diff_hash,
        content_complete=content_complete,
    )
    return GitState(
        root=str(root),
        head_sha=head_sha,
        branch=branch,
        detached=detached,
        unborn=unborn,
        dirty=dirty,
        status_entries=tuple(entries),
        tracked_diff_hash=tracked_diff_hash,
        index_diff_hash=index_diff_hash,
        untracked_fingerprint=untracked_fingerprint,
        environment_fingerprint=env_fp,
        fingerprint=fingerprint,
        base_sha=resolved_base,
        content_complete=content_complete,
        truncated=truncated,
    )


def clone_repository(
    runner: CommandRunner,
    source: str | Path,
    destination: str | Path,
    *,
    timeout: float = 300.0,
) -> str:
    destination_path = Path(destination).expanduser().resolve()
    if destination_path.exists() and any(destination_path.iterdir()):
        raise GitError(f"clone destination is not empty: {destination_path}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    result = run_git(
        runner,
        destination_path.parent,
        ["clone", "--no-hardlinks", str(source), str(destination_path)],
        timeout=timeout,
    )
    if result.returncode != 0:
        raise GitError(
            f"git clone failed: {(result.stderr or result.stdout).strip()[:1000]}"
        )
    return str(destination_path)


def prepare_clone(
    runner: CommandRunner,
    source: str | Path,
    destination: str | Path,
    *,
    branch: str,
    base_ref: str = "HEAD",
    timeout: float = 300.0,
) -> str:
    """Clone and create a local contribution branch without touching the source."""
    if not branch.strip():
        raise ValidationError("prepared clone branch must be non-empty")
    root = clone_repository(runner, source, destination, timeout=timeout)
    git_or_raise(
        runner, root, ["checkout", "-B", branch, base_ref], timeout=timeout
    )
    return root


def create_worktree_branch(
    runner: CommandRunner,
    repository_path: str | Path,
    destination: str | Path,
    base_ref: str,
    *,
    branch: str,
    timeout: float = 120.0,
) -> str:
    destination_path = Path(destination).expanduser().resolve()
    if destination_path.exists() and any(destination_path.iterdir()):
        raise GitError(f"worktree destination is not empty: {destination_path}")
    repository_path = Path(repository_path).expanduser().resolve()
    result = run_git(
        runner,
        repository_path,
        ["worktree", "add", "-b", branch, str(destination_path), base_ref],
        timeout=timeout,
    )
    if result.returncode != 0:
        raise GitError(
            f"git worktree add failed: {(result.stderr or result.stdout).strip()[:1000]}"
        )
    return str(destination_path)


def current_branch(runner: CommandRunner, path: str | Path) -> str | None:
    result = run_git(
        runner, path, ["symbolic-ref", "--quiet", "--short", "HEAD"]
    )
    return result.stdout.strip() if result.returncode == 0 else None


def create_worktree(
    runner: CommandRunner,
    repository_path: str | Path,
    destination: str | Path,
    base_ref: str,
    *,
    timeout: float = 120.0,
) -> str:
    destination_path = Path(destination).expanduser().resolve()
    if destination_path.exists() and any(destination_path.iterdir()):
        raise GitError(f"worktree destination is not empty: {destination_path}")
    repository_path = Path(repository_path).expanduser().resolve()
    result = run_git(
        runner,
        repository_path,
        ["worktree", "add", "--detach", str(destination_path), base_ref],
        timeout=timeout,
    )
    if result.returncode != 0:
        raise GitError(
            f"git worktree add failed: {(result.stderr or result.stdout).strip()[:1000]}"
        )
    return str(destination_path)


_BROAD_PATHSPECS = frozenset(
    {".", "..", "./", "../", "*", ":/", ":/*", "--all", "-A", "-u", "--update"}
)


def _validate_commit_paths(root: str | Path, paths: Sequence[str] | None) -> list[str]:
    """Validate explicit file pathspecs without resolving untrusted symlinks."""
    if paths is None or isinstance(paths, str):
        raise ValidationError(
            "commit requires an explicit non-empty list of file paths; "
            "all-path staging (git add -A / git add .) is not allowed"
        )
    root_path = Path(root).expanduser().resolve()
    selected: list[str] = []
    for raw in paths:
        if not isinstance(raw, str):
            raise ValidationError("commit paths must be strings")
        if not raw.strip():
            raise ValidationError("commit paths must be non-empty")
        value = raw
        if "\x00" in value:
            raise ValidationError("commit path contains a NUL byte")
        if value in _BROAD_PATHSPECS:
            raise ValidationError(
                f"broad pathspec {value!r} is not allowed; name each file explicitly"
            )
        if value.startswith("-"):
            raise ValidationError(
                f"commit path {value!r} would be parsed as an option; pass a file path"
            )
        if value.startswith(":"):
            raise ValidationError(
                f"commit pathspec magic is not allowed: {value!r}"
            )
        if any(character in value for character in ("*", "?", "[", "]")):
            raise ValidationError(
                f"glob pathspec {value!r} is not allowed; name each file explicitly"
            )
        if value.endswith("/") or value.endswith("\\"):
            raise ValidationError(
                f"directory pathspec {value!r} is not allowed; name each file explicitly"
            )
        candidate = Path(value)
        if candidate.is_absolute() or any(part in ("..", ".git") for part in candidate.parts):
            raise ValidationError(f"commit path escapes or targets .git: {value!r}")
        if not candidate.parts or str(candidate) in ("", "."):
            raise ValidationError(f"invalid commit path: {value!r}")
        target = root_path / candidate
        try:
            target.relative_to(root_path)
        except ValueError as exc:
            raise ValidationError(f"commit path escapes the worktree: {value!r}") from exc
        if target.exists() and not target.is_symlink() and target.is_dir():
            raise ValidationError(
                f"commit path {value!r} is a directory; name each file explicitly"
            )
        normalized = candidate.as_posix()
        if normalized not in selected:
            selected.append(normalized)
    if not selected:
        raise ValidationError(
            "commit requires at least one explicit file path; all-path staging is not allowed"
        )
    return selected


def stage_and_commit(
    runner: CommandRunner,
    worktree: str | Path,
    message: str,
    *,
    paths: Sequence[str] | None = None,
    timeout: float = 120.0,
) -> str:
    """Stage only named files and commit them without sweeping the user index."""
    if not message.strip():
        raise ValidationError("commit message must be non-empty")
    root = find_git_root(runner, worktree)
    selected = _validate_commit_paths(root, paths)
    # git add itself rejects missing or ignored explicit paths, so the cached
    # diff after staging is the authoritative "did anything change?" check.
    git_or_raise(runner, root, ["add", "--", *selected], timeout=timeout)
    staged = run_git(
        runner, root, ["diff", "--cached", "--quiet", "--", *selected], timeout=timeout
    )
    if staged.returncode == 0:
        raise GitError("nothing staged to commit in the selected paths")
    if staged.returncode != 1:
        raise GitError(
            f"git diff failed for selected paths: {staged.stderr.strip()[:1000]}"
        )
    # --only restricts the commit to the named paths and leaves staged changes
    # for every other path untouched in the user's index.
    git_or_raise(
        runner,
        root,
        ["commit", "--only", "-m", message, "--", *selected],
        timeout=timeout,
    )
    return git_or_raise(runner, root, ["rev-parse", "HEAD"], timeout=timeout).stdout.strip()


def remote_branch_sha(
    runner: CommandRunner,
    repository_path: str | Path,
    remote: str,
    branch: str,
    *,
    timeout: float = 60.0,
) -> str | None:
    result = run_git(
        runner,
        repository_path,
        ["ls-remote", "--heads", remote, f"refs/heads/{branch}"],
        timeout=timeout,
    )
    if result.returncode != 0:
        raise GitError(f"git ls-remote failed: {result.stderr.strip()[:1000]}")
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
            return parts[0]
    return None


def push_branch(
    runner: CommandRunner,
    repository_path: str | Path,
    *,
    remote: str,
    branch: str,
    expected_remote_sha: str | None,
    allow_create: bool = False,
    timeout: float = 180.0,
) -> str:
    """Push only when the observed remote tip matches the expected tip."""
    current = remote_branch_sha(runner, repository_path, remote, branch, timeout=timeout)
    if current != expected_remote_sha:
        if expected_remote_sha is None and current is None and allow_create:
            pass
        else:
            raise GitError(
                f"remote {remote}/{branch} moved: expected {expected_remote_sha!r}, "
                f"found {current!r}; refusing to force"
            )
    head = git_or_raise(
        runner, repository_path, ["rev-parse", "HEAD"], timeout=timeout
    ).stdout.strip()
    git_or_raise(
        runner,
        repository_path,
        ["push", remote, f"HEAD:refs/heads/{branch}"],
        timeout=timeout,
    )
    observed = remote_branch_sha(runner, repository_path, remote, branch, timeout=timeout)
    if observed != head:
        raise GitError(
            f"push verification failed: remote {branch} is {observed!r}, expected {head!r}"
        )
    return head


def current_remote_url(runner: CommandRunner, repository_path: str | Path, remote: str = "origin") -> str | None:
    result = run_git(runner, repository_path, ["remote", "get-url", remote])
    return result.stdout.strip() if result.returncode == 0 else None


def _parse_push_instead_of_config(raw: str) -> list[tuple[str, str]]:
    """Parse NUL-delimited ``git config --get-regexp`` key/value records.

    ``--null`` separates each key from its value with a newline and terminates
    every record with NUL. Values may themselves contain newlines, so only the
    first newline in a record is a separator. Any other shape is malformed and
    must fail closed rather than be mistaken for "no matching rewrite".
    """
    if not raw:
        raise GitError(
            "git config --null --get-regexp reported success without output"
        )
    if not raw.endswith("\x00"):
        raise GitError(
            "git config --null --get-regexp output was not NUL-terminated"
        )
    rules: list[tuple[str, str]] = []
    for record in raw[:-1].split("\x00"):
        if not record:
            raise GitError(
                "git config --null --get-regexp output contained an empty record"
            )
        key, separator, prefix = record.partition("\n")
        if (
            not separator
            or not key
            or not key.casefold().startswith("url.")
            or not key.casefold().endswith(".pushinsteadof")
        ):
            raise GitError(
                "git config --null --get-regexp output had an unexpected record"
            )
        rules.append((key, prefix))
    return rules


def _configured_push_instead_of_rules(
    runner: CommandRunner,
    repository_path: str | Path,
    *,
    timeout: float,
) -> list[tuple[str, str]]:
    """Read fully effective pushInsteadOf rules without changing config."""
    result = run_git(
        runner,
        repository_path,
        [
            "config",
            "--null",
            "--get-regexp",
            r"^url\..*\.pushinsteadof$",
        ],
        timeout=timeout,
    )
    if result.timed_out or result.cancelled or result.truncated:
        raise GitError(
            "git config --null --get-regexp did not return complete output"
        )
    # Git uses exit status 1, with no output, when no rule matches. Any other
    # nonzero status (including a diagnostic on stderr) is a real error.
    if result.returncode == 1 and not result.stdout and not result.stderr:
        return []
    if result.returncode != 0:
        raise GitError(
            f"git config --null --get-regexp failed ({result.returncode}): "
            f"{(result.stderr or result.stdout).strip()[:1000]}"
        )
    return _parse_push_instead_of_config(result.stdout)


def concrete_url_resolution(
    runner: CommandRunner,
    repository_path: str | Path,
    url: str,
    *,
    timeout: float = 30.0,
) -> dict[str, list[str]]:
    """Inspect a concrete URL through Git's effective rewrite configuration.

    ``git ls-remote --get-url`` applies ``url.*.insteadOf`` and prints the
    resolved fetch URL without contacting any transport. It does not apply
    ``url.*.pushInsteadOf``, so push rules are inspected separately through a
    NUL-delimited ``git config`` query. When any push rewrite prefix could
    match, the resolved push target is intentionally left unknown (``push`` is
    empty) and ``push_rewrite_matches`` names the configured rules that blocked
    it. No temporary remote, config write, shell, or network access is used.
    """
    value = str(url).strip()
    if not value:
        raise ValidationError("remote URL must be non-empty")
    fetch = run_git(
        runner,
        repository_path,
        ["ls-remote", "--get-url", value],
        timeout=timeout,
    )
    if fetch.timed_out or fetch.cancelled or fetch.truncated:
        raise GitError(
            "git ls-remote --get-url did not return complete output"
        )
    if fetch.returncode != 0:
        raise GitError(
            f"git ls-remote --get-url failed ({fetch.returncode}): "
            f"{(fetch.stderr or fetch.stdout).strip()[:1000]}"
        )
    resolved = fetch.stdout[:-1] if fetch.stdout.endswith("\n") else fetch.stdout
    if not resolved or "\n" in resolved or "\r" in resolved:
        raise GitError(
            "git ls-remote --get-url did not return exactly one resolved URL"
        )
    push_rewrite_matches = [
        f"{key} -> {prefix!r}"
        for key, prefix in _configured_push_instead_of_rules(
            runner, repository_path, timeout=timeout
        )
        if value.startswith(prefix) or resolved.startswith(prefix)
    ]
    return {
        "fetch": [resolved],
        "push": [] if push_rewrite_matches else [resolved],
        "push_rewrite_matches": push_rewrite_matches,
    }


def current_push_urls(
    runner: CommandRunner,
    repository_path: str | Path,
    remote: str = "origin",
) -> list[str]:
    """Return Git's effective push URL(s) for a remote.

    ``git remote get-url --push --all`` applies configured pushurl values and
    url.*.pushInsteadOf/insteadOf rewrites using Git's own resolution rules. An
    empty list means the remote (or its push target) is not configured.
    """
    result = run_git(
        runner,
        repository_path,
        ["remote", "get-url", "--push", "--all", remote],
    )
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]
