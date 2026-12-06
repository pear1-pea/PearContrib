from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from pearcontrib.errors import ArtifactCorruptionError, ArtifactPathError
from pearcontrib.service import Core
from support import FakeClock


class ArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.core = Core.open(self.root / "state", clock=FakeClock())

    def tearDown(self) -> None:
        self.core.close()
        self.temporary.cleanup()

    def test_content_addressed_write_read_and_deduplication(self) -> None:
        first = self.core.artifacts.put_bytes(
            b"hello artifact", media_type="text/plain", original_name="hello.txt"
        )
        second = self.core.artifacts.put_bytes(b"hello artifact", media_type="text/plain")
        self.assertEqual(first, second)
        self.assertEqual(self.core.artifacts.read_bytes(first), b"hello artifact")
        row = self.core.artifacts.get(first)
        self.assertEqual(row["byte_size"], len(b"hello artifact"))
        self.assertTrue(self.core.artifacts.verify(first))
        report = self.core.artifacts.verify_all()
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], 1)

    def test_traversal_and_symlink_escape_are_rejected(self) -> None:
        for relative in ("../outside", "/etc/passwd", "sha256/../../outside", ""):
            with self.assertRaises(ArtifactPathError):
                self.core.artifacts.resolve_relative(relative)
        outside = self.root / "outside"
        outside.mkdir()
        link = self.core.artifacts.root / "escape-link"
        os.symlink(outside, link)
        with self.assertRaises(ArtifactPathError):
            self.core.artifacts.resolve_relative("escape-link/file.txt")

    def test_corruption_is_detected_and_reported(self) -> None:
        artifact_id = self.core.artifacts.put_bytes(b"original")
        row = self.core.artifacts.get(artifact_id)
        target = self.core.artifacts.resolve_relative(str(row["relative_path"]))
        target.write_bytes(b"tampered")
        with self.assertRaises(ArtifactCorruptionError):
            self.core.artifacts.read_bytes(artifact_id)
        report = self.core.doctor()
        self.assertFalse(report["ok"])
        self.assertEqual(report["artifacts"]["corrupt"], [artifact_id])

    def test_missing_artifact_bytes_are_detected(self) -> None:
        artifact_id = self.core.artifacts.put_bytes(b"bytes")
        row = self.core.artifacts.get(artifact_id)
        self.core.artifacts.resolve_relative(str(row["relative_path"])).unlink()
        report = self.core.artifacts.verify_all()
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], [artifact_id])


if __name__ == "__main__":
    unittest.main()
