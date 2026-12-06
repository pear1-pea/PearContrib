from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import bootstrap
from pearcontrib.errors import ValidationError
from pearcontrib.gitops import (
    GitError,
    concrete_url_resolution,
    create_worktree,
    push_branch,
    remote_branch_sha,
    stage_and_commit,
)
from phase2_support import Phase2Runner, init_git_repo, run_git


class GitRemoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.repo = init_git_repo(self.base / "repo")
        self.remote = self.base / "remote.git"
        self.remote.mkdir()
        run_git(self.remote, "init", "--bare")
        run_git(self.repo, "remote", "add", "origin", str(self.remote))
        self.runner = Phase2Runner(fake_gh=object())

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_push_checks_expected_sha_and_never_forces(self) -> None:
        head = run_git(self.repo, "rev-parse", "HEAD")
        self.assertIsNone(remote_branch_sha(self.runner, self.repo, "origin", "feature"))
        pushed = push_branch(
            self.runner,
            self.repo,
            remote="origin",
            branch="feature",
            expected_remote_sha=None,
            allow_create=True,
        )
        self.assertEqual(pushed, head)
        self.assertEqual(
            remote_branch_sha(self.runner, self.repo, "origin", "feature"), head
        )
        (self.repo / "code.py").write_text("VALUE = 3\n", encoding="utf-8")
        new_head = stage_and_commit(
            self.runner, self.repo, "update", paths=["code.py"]
        )
        push_branch(
            self.runner,
            self.repo,
            remote="origin",
            branch="feature",
            expected_remote_sha=head,
        )
        self.assertEqual(
            remote_branch_sha(self.runner, self.repo, "origin", "feature"), new_head
        )

        other = init_git_repo(self.base / "other")
        run_git(other, "remote", "add", "origin", str(self.remote))
        run_git(other, "fetch", "origin")
        run_git(other, "checkout", "-B", "feature", "origin/feature")
        (other / "remote.txt").write_text("remote movement", encoding="utf-8")
        remote_head = stage_and_commit(
            self.runner, other, "remote update", paths=["remote.txt"]
        )
        run_git(other, "push", "origin", "HEAD:refs/heads/feature")
        with self.assertRaises(GitError):
            push_branch(
                self.runner,
                self.repo,
                remote="origin",
                branch="feature",
                expected_remote_sha=new_head,
            )
        self.assertEqual(
            remote_branch_sha(self.runner, self.repo, "origin", "feature"),
            remote_head,
        )

    def test_concrete_url_resolution_reads_real_fetch_rewrites_without_transport(
        self,
    ) -> None:
        source = "https://github.com/acme/widget.git"
        plain = concrete_url_resolution(self.runner, self.repo, source)
        self.assertEqual(
            plain,
            {
                "fetch": [source],
                "push": [source],
                "push_rewrite_matches": [],
            },
        )
        rewritten = str((self.base / "rewritten.git").resolve())
        run_git(
            self.repo,
            "config",
            f"url.{rewritten}/.insteadOf",
            "https://github.com/acme/",
        )
        resolution = concrete_url_resolution(self.runner, self.repo, source)
        self.assertEqual(resolution["fetch"], [f"{rewritten}/widget.git"])
        self.assertEqual(resolution["push"], [f"{rewritten}/widget.git"])
        self.assertEqual(resolution["push_rewrite_matches"], [])

    def test_matching_push_instead_of_prefix_is_reported_as_unknown(self) -> None:
        source = "https://github.com/acme/widget.git"
        rewritten = str((self.base / "rewritten.git").resolve())
        run_git(
            self.repo,
            "config",
            f"url.{rewritten}/.pushInsteadOf",
            "https://github.com/acme/",
        )
        resolution = concrete_url_resolution(self.runner, self.repo, source)
        self.assertEqual(resolution["fetch"], [source])
        self.assertEqual(resolution["push"], [])
        self.assertTrue(resolution["push_rewrite_matches"])
        with self.assertRaisesRegex(ValidationError, "rewritten again"):
            bootstrap.require_stable_push_url(
                self.runner, workspace_path=str(self.repo), push_url=source
            )

    def test_identity_push_instead_of_rule_is_conservatively_blocked(self) -> None:
        source = "https://github.com/acme/widget.git"
        run_git(
            self.repo,
            "config",
            f"url.{source}/.pushInsteadOf",
            source,
        )
        resolution = concrete_url_resolution(self.runner, self.repo, source)
        self.assertEqual(resolution["fetch"], [source])
        self.assertEqual(resolution["push"], [])
        self.assertTrue(resolution["push_rewrite_matches"])
        with self.assertRaisesRegex(ValidationError, "rewritten again"):
            bootstrap.require_stable_push_url(
                self.runner, workspace_path=str(self.repo), push_url=source
            )

    def test_temporary_worktree_does_not_edit_user_checkout(self) -> None:
        original_head = run_git(self.repo, "rev-parse", "HEAD")
        destination = self.base / "isolated-worktree"
        created = create_worktree(self.runner, self.repo, destination, "HEAD")
        self.assertEqual(Path(created), destination.resolve())
        self.assertTrue((destination / "code.py").is_file())
        self.assertEqual(run_git(self.repo, "rev-parse", "HEAD"), original_head)
        self.assertFalse((destination / "user-change.txt").exists())


if __name__ == "__main__":
    unittest.main()
