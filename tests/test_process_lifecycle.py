from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from pearcontrib.subprocess_runner import SubprocessRunner


def _child_writer(marker: Path, delay: float = 0.7) -> str:
    return (
        "import pathlib, time\n"
        f"time.sleep({delay!r})\n"
        f"pathlib.Path({str(marker)!r}).write_text('late', encoding='utf-8')\n"
    )


class ProcessLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.runner = SubprocessRunner(max_output_bytes=2000)

    def tearDown(self) -> None:
        # Fixture children are terminated by the runner; give the OS a moment
        # to reap any orphan before removing the temporary directory.
        time.sleep(0.05)
        self.temporary.cleanup()

    def test_timeout_stops_descendant_writer(self) -> None:
        marker = self.base / "timeout-marker"
        child = _child_writer(marker)
        parent = (
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "time.sleep(3)\n"
        )
        result = self.runner.run(
            [sys.executable, "-c", parent], cwd=str(self.base), timeout=0.2
        )
        self.assertTrue(result.timed_out)
        self.assertEqual(result.returncode, 124)
        self.assertTrue(result.descendants_stopped)
        self.assertFalse(marker.exists())
        time.sleep(0.9)
        self.assertFalse(marker.exists())
        if os.name == "posix":
            self.assertTrue(result.process_group_isolated)

    def test_normal_parent_exit_stops_lingering_child(self) -> None:
        marker = self.base / "parent-exit-marker"
        child = _child_writer(marker)
        parent = (
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        )
        result = self.runner.run(
            [sys.executable, "-c", parent], cwd=str(self.base), timeout=5
        )
        self.assertFalse(result.timed_out)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.descendants_stopped)
        self.assertFalse(marker.exists())
        time.sleep(0.9)
        self.assertFalse(marker.exists())

    def test_cancel_stops_command_group(self) -> None:
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        try:
            result = self.runner.run(
                [sys.executable, "-c", "import time; time.sleep(3)"],
                cwd=str(self.base),
                timeout=10,
                cancel_event=cancel,
            )
        finally:
            timer.cancel()
            timer.join(timeout=1.0)
        self.assertTrue(result.cancelled)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.returncode, 130)
        self.assertTrue(result.descendants_stopped)

    def test_large_output_is_bounded_while_running(self) -> None:
        code = (
            "import sys\n"
            "sys.stdout.write('x' * 10000)\n"
            "sys.stderr.write('y' * 10000)\n"
        )
        result = self.runner.run(
            [sys.executable, "-c", code], cwd=str(self.base), timeout=5
        )
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.truncated)
        self.assertLessEqual(
            len(result.stdout.encode("utf-8")) + len(result.stderr.encode("utf-8")),
            2000,
        )


if __name__ == "__main__":
    unittest.main()
