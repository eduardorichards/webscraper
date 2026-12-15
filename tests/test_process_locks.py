"""utils/process_locks.py and the analysis pass yielding to a pending deploy (main.py)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import main
from utils import process_locks


class TestLivePid(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "x.lock"

    def test_running_process(self):
        self.path.write_text(f"{os.getpid()} 2026-12-15T10:00:00Z\n")
        self.assertEqual(process_locks.live_pid(self.path), os.getpid())

    def test_stale_missing_and_garbage(self):
        self.path.write_text("2147483646\n")  # Not running
        self.assertIsNone(process_locks.live_pid(self.path))
        self.path.write_text("garbage\n")
        self.assertIsNone(process_locks.live_pid(self.path))
        self.path.write_text("")
        self.assertIsNone(process_locks.live_pid(self.path))
        self.assertIsNone(process_locks.live_pid(Path(self.tmp.name) / "missing"))

    def test_pid_zero_or_negative_is_never_alive(self):
        self.assertFalse(process_locks.pid_alive(0))
        self.assertFalse(process_locks.pid_alive(-5))


class TestDeployPendingReason(unittest.TestCase):
    def test_reason_only_while_a_deploy_worker_is_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(main, "LOG_DIR", Path(tmp)):
                self.assertIsNone(main.deploy_pending_reason())
                (Path(tmp) / "deploy.pending").write_text(f"{os.getpid()} 2026-12-15T10:00:00Z\n")
                self.assertIn(f"PID {os.getpid()}", main.deploy_pending_reason())
                (Path(tmp) / "deploy.pending").write_text("2147483646 2026-12-15T10:00:00Z\n")
                self.assertIsNone(main.deploy_pending_reason())  # Stale file

    def test_only_the_analyze_phase_yields(self):
        with mock.patch.object(main, "analyze_keywords") as analyze, \
                mock.patch.object(main, "multiple_search"):
            main.run(main.parse_args(["--phase", "analyze"]))
            self.assertIs(analyze.call_args.kwargs["should_stop"], main.deploy_pending_reason)
            analyze.reset_mock()
            main.run(main.parse_args([]))  # A bare run keeps going: a deploy waits for it
            self.assertNotIn("should_stop", analyze.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
