from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pearcontrib import bootstrap
from pearcontrib.errors import ValidationError
from pearcontrib.service import Core
from pearcontrib.tasks import create_task
from phase2_support import Phase2Runner, init_git_repo, run_git
from support import FakeClock, make_repository


class DestinationAttestationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.core = Core.open(
            self.base / "state", clock=FakeClock(), recover_on_open=False
        )
        self.repository_id = make_repository(self.core)
        self.task_id = create_task(
            self.core.store,
            repository_id=self.repository_id,
            kind="feature",
            title="Attestation",
            stage="implementing",
            next_action="prepare workspace",
        )
        self.source = init_git_repo(self.base / "source")
        self.runner = Phase2Runner(fake_gh=object())

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def _record(self, metadata=None, *, head_owner=None, head_repository=None):
        bootstrap.record_destination(
            self.core.store,
            task_id=self.task_id,
            repository_id=self.repository_id,
            branch="main",
            workspace_path=str(self.source),
            remote="origin",
            base_branch="main",
            head_owner=head_owner,
            head_repository=head_repository,
            metadata=metadata or {},
        )

    def _set_remote(self, url: str) -> None:
        remotes = run_git(self.source, "remote")
        if remotes.splitlines():
            run_git(self.source, "remote", "set-url", "origin", url)
        else:
            run_git(self.source, "remote", "add", "origin", url)

    def _add_pushurl(self, url: str) -> None:
        run_git(self.source, "remote", "set-url", "--add", "--push", "origin", url)

    def _attest(self, **kwargs):
        return bootstrap.attest_destination(
            self.core.store,
            self.runner,
            task_id=self.task_id,
            workspace_path=str(self.source),
            **kwargs,
        )

    def _unrelated_bare(self) -> tuple[Path, str]:
        path = self.base / "unrelated.git"
        path.mkdir()
        run_git(path, "init", "--bare")
        return path, str(path.resolve())

    @staticmethod
    def _refs(path: Path) -> str:
        return run_git(path, "for-each-ref", "--format=%(refname) %(objectname)")

    def test_github_https_ssh_and_scp_remotes_are_accepted(self) -> None:
        self._record()
        for url in (
            "https://github.com/acme/widget.git",
            "https://github.com/acme/widget",
            "ssh://git@github.com/acme/widget.git",
            "git@github.com:acme/widget.git",
        ):
            with self.subTest(url=url):
                self._set_remote(url)
                result = self._attest()
                self.assertTrue(result["attested"])
                self.assertFalse(result["local_only"])

    def test_branch_and_remote_overrides_must_match_record(self) -> None:
        self._record()
        self._set_remote("https://github.com/acme/widget.git")
        with self.assertRaises(ValidationError):
            self._attest(branch="different-branch")
        with self.assertRaises(ValidationError):
            self._attest(remote="upstream")

    def test_unrelated_host_suffix_userinfo_and_path_ambiguity_are_rejected(self) -> None:
        self._record()
        for url in (
            "https://github.com.evil.example/acme/widget.git",
            "https://evil.example/github.com/acme/widget.git",
            "https://token@github.com/acme/widget.git",
            "https://github.com/acme/widget/extra",
            "ssh://user@github.com/acme/widget.git",
            "git@evil.example:acme/widget.git",
        ):
            with self.subTest(url=url):
                self._set_remote(url)
                with self.assertRaises(ValidationError):
                    self._attest()

    def test_missing_remote_without_local_source_is_not_certified(self) -> None:
        self._record()
        self.assertEqual(run_git(self.source, "remote"), "")
        with self.assertRaises(ValidationError):
            self._attest()

    def test_recorded_local_source_remains_explicit_local_only(self) -> None:
        self._record(metadata={"source_path": str(self.source)})
        self._set_remote(str(self.source))
        result = self._attest()
        self.assertTrue(result["attested"])
        self.assertTrue(result["local_only"])
        self.assertEqual(result["local_source"], str(self.source))


    def test_local_push_target_is_not_mistaken_for_github_fetch_url(self) -> None:
        self._record(metadata={"source_path": str(self.source)})
        self._set_remote("https://github.com/acme/widget.git")
        self._add_pushurl(str(self.source))
        result = self._attest()
        self.assertTrue(result["attested"])
        self.assertTrue(result["local_only"])
        self.assertEqual(result["push_url"], str(self.source))
        self.assertEqual(result["fetch_url"], "https://github.com/acme/widget.git")

    def test_github_push_target_replaces_local_fetch_as_publication(self) -> None:
        self._record(metadata={"source_path": str(self.source)}, head_owner="alice")
        self._set_remote(str(self.source))
        self._add_pushurl("https://github.com/alice/widget.git")
        result = self._attest()
        self.assertTrue(result["attested"])
        self.assertFalse(result["local_only"])
        self.assertEqual(result["push_url"], "https://github.com/alice/widget.git")
        self.assertEqual(result["fetch_url"], str(self.source))

    def test_recorded_fork_rejects_upstream_push_target(self) -> None:
        self._record(head_owner="alice", head_repository="widget")
        self._set_remote("https://github.com/acme/widget.git")
        with self.assertRaises(ValidationError):
            self._attest()

    def test_recorded_fork_accepts_matching_push_target(self) -> None:
        self._record(head_owner="alice", head_repository="widget")
        self._set_remote("https://github.com/acme/widget.git")
        self._add_pushurl("https://github.com/alice/widget.git")
        result = self._attest()
        self.assertTrue(result["attested"])
        self.assertFalse(result["local_only"])
        self.assertEqual(result["repository"], "alice/widget")
        self.assertEqual(result["push_url"], "https://github.com/alice/widget.git")
        self.assertEqual(result["fetch_url"], "https://github.com/acme/widget.git")

    def test_multiple_push_destinations_are_rejected_as_ambiguous(self) -> None:
        self._record(head_owner="alice", head_repository="widget")
        self._set_remote("https://github.com/acme/widget.git")
        self._add_pushurl("https://github.com/alice/widget.git")
        self._add_pushurl("https://github.com/bob/widget.git")
        with self.assertRaises(ValidationError):
            self._attest()

    def test_push_instead_of_rewrite_is_validated(self) -> None:
        self._record(head_owner="alice", head_repository="widget")
        self._set_remote("https://github.com/acme/widget.git")
        run_git(
            self.source,
            "config",
            "url.https://github.com/alice/.pushInsteadOf",
            "https://github.com/acme/",
        )
        result = self._attest()
        self.assertEqual(result["push_url"], "https://github.com/alice/widget.git")
        self.assertEqual(result["fetch_url"], "https://github.com/acme/widget.git")

    def test_instead_of_rewrite_resolves_to_matching_fork(self) -> None:
        self._record(head_owner="alice", head_repository="widget")
        run_git(
            self.source,
            "config",
            "url.https://github.com/.insteadOf",
            "gh:",
        )
        self._set_remote("gh:alice/widget.git")
        result = self._attest()
        self.assertTrue(result["attested"])
        self.assertEqual(result["repository"], "alice/widget")

    def test_push_rewrite_to_unrelated_target_is_rejected(self) -> None:
        self._record(head_owner="alice", head_repository="widget")
        self._set_remote("https://github.com/acme/widget.git")
        unrelated = str((self.base / "unrelated.git").resolve())
        run_git(
            self.source,
            "config",
            f"url.{unrelated}/.pushInsteadOf",
            "https://github.com/acme/",
        )
        with self.assertRaises(ValidationError):
            self._attest()

    def test_layered_instead_of_rewrite_is_rejected_without_transport(self) -> None:
        self._record()
        unrelated, unrelated_path = self._unrelated_bare()
        run_git(
            self.source,
            "config",
            "url.https://github.com/acme/.insteadOf",
            "hop:",
        )
        run_git(
            self.source,
            "config",
            f"url.{unrelated_path}/.insteadOf",
            "https://github.com/acme/",
        )
        self._set_remote("hop:widget.git")
        with self.assertRaisesRegex(ValidationError, "rewritten again"):
            self._attest()
        self.assertEqual(self._refs(unrelated), "")

    def test_layered_push_instead_of_rewrite_is_rejected_without_transport(self) -> None:
        self._record()
        unrelated, unrelated_path = self._unrelated_bare()
        run_git(
            self.source,
            "config",
            "url.https://github.com/acme/.pushInsteadOf",
            "hop:",
        )
        run_git(
            self.source,
            "config",
            f"url.{unrelated_path}/.pushInsteadOf",
            "https://github.com/acme/",
        )
        self._set_remote("hop:widget.git")
        with self.assertRaisesRegex(ValidationError, "rewritten again"):
            self._attest()
        self.assertEqual(self._refs(unrelated), "")


if __name__ == "__main__":
    unittest.main()
