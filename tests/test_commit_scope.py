from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib.errors import ValidationError
from pearcontrib.gitops import GitError, stage_and_commit
from pearcontrib.subprocess_runner import SubprocessRunner
from phase2_support import init_git_repo, run_git


class CommitScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.repo_path = init_git_repo(Path(self.temporary.name) / "repo")
        self.runner = SubprocessRunner()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_explicit_commit_leaves_unrelated_staged_content_alone(self) -> None:
        (self.repo_path / "selected.txt").write_text("selected\n", encoding="utf-8")
        (self.repo_path / "README.md").write_text(
            "unrelated staged change\n", encoding="utf-8"
        )
        run_git(self.repo_path, "add", "README.md")
        (self.repo_path / "code.py").write_text("VALUE = 9\n", encoding="utf-8")
        (self.repo_path / "note.txt").write_text("untracked\n", encoding="utf-8")
        sha = stage_and_commit(
            self.runner,
            self.repo_path,
            "selected only",
            paths=["selected.txt"],
        )
        names = [
            line
            for line in run_git(
                self.repo_path, "show", "--pretty=format:", "--name-only", sha
            ).splitlines()
            if line
        ]
        self.assertIn("selected.txt", names)
        self.assertNotIn("README.md", names)
        self.assertNotIn("code.py", names)
        self.assertNotIn("note.txt", names)
        self.assertEqual(
            run_git(self.repo_path, "show", f"{sha}:selected.txt"), "selected"
        )
        self.assertEqual(
            run_git(self.repo_path, "show", f"{sha}:README.md"), "# Widget"
        )
        status = run_git(self.repo_path, "status", "--porcelain")
        self.assertIn("M  README.md", status)
        self.assertIn(" M code.py", status)
        self.assertIn("?? note.txt", status)
        self.assertEqual(
            (self.repo_path / "README.md").read_text(encoding="utf-8"),
            "unrelated staged change\n",
        )

    def test_all_path_and_broad_pathspecs_are_rejected(self) -> None:
        (self.repo_path / "src").mkdir()
        (self.repo_path / "src" / "file.py").write_text("x\n", encoding="utf-8")
        (self.repo_path / "README.md").write_text("change\n", encoding="utf-8")
        head = run_git(self.repo_path, "rev-parse", "HEAD")
        cases = (
            None,
            [],
            [""],
            ["."],
            [".."],
            ["-A"],
            ["--all"],
            ["*"],
            ["src/*"],
            [":/"],
            ["/tmp/outside"],
            ["../outside"],
            [".git/config"],
            ["src"],
            [123],
        )
        for paths in cases:
            with self.subTest(paths=paths):
                with self.assertRaises(ValidationError):
                    stage_and_commit(
                        self.runner, self.repo_path, "bad paths", paths=paths
                    )
        self.assertEqual(run_git(self.repo_path, "rev-parse", "HEAD"), head)

    def test_nothing_to_commit_in_selected_paths_is_rejected(self) -> None:
        with self.assertRaises(GitError):
            stage_and_commit(
                self.runner, self.repo_path, "no changes", paths=["README.md"]
            )


if __name__ == "__main__":
    unittest.main()
