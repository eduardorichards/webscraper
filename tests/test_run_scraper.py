"""Tests for run_scraper.sh (the cron wrapper): argument forwarding, log lines
and the shared lock. Runs the script in a temp project dir with a fake
virtualenv and a fake main.py that only records its arguments."""

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FAKE_MAIN = textwrap.dedent("""\
    import json, os, sys
    print("FAKE_MAIN_ARGS=" + json.dumps(sys.argv[1:]))
    locks = sorted(n for n in os.listdir(os.environ["LOG_DIR"]) if n.endswith(".lock"))
    print("FAKE_MAIN_LOCKS=" + ",".join(locks))
""")


@unittest.skipUnless(shutil.which("bash"), "bash not available")
class TestRunScraper(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        shutil.copy(str(PROJECT_ROOT / "run_scraper.sh"), str(self.project / "run_scraper.sh"))
        (self.project / "main.py").write_text(FAKE_MAIN)
        bin_dir = self.project / "venv" / "bin"
        bin_dir.mkdir(parents=True)
        os.symlink(sys.executable, str(bin_dir / "python"))
        (bin_dir / "activate").write_text('export PATH="%s:$PATH"\n' % bin_dir)
        self.log_dir = self.project / "logs"

    def _run(self, *args):
        env = dict(os.environ, LOG_DIR=str(self.log_dir))
        result = subprocess.run(["bash", str(self.project / "run_scraper.sh")] + list(args),
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (self.log_dir / "cron.log").read_text()

    def test_forwards_arguments_and_logs_them(self):
        log = self._run("--source", "ats")
        self.assertIn('FAKE_MAIN_ARGS=["--source", "ats"]', log)
        self.assertIn("- Starting scraper run (--source ats)\n", log)
        self.assertIn("- Scraper run finished (--source ats)\n", log)
        self.assertFalse((self.log_dir / "scraper.lock").exists())

    def test_no_arguments_unchanged(self):
        log = self._run()
        self.assertIn("FAKE_MAIN_ARGS=[]", log)
        self.assertIn("- Starting scraper run\n", log)
        self.assertIn("- Scraper run finished\n", log)

    def test_live_lock_skips_run(self):
        # Any run (LinkedIn or ATS) holding the shared lock makes the other skip
        self.log_dir.mkdir()
        (self.log_dir / "scraper.lock").write_text("%d\n" % os.getpid())
        log = self._run("--source", "ats")
        self.assertIn("Scraper already running (PID %d), skipping run (--source ats)."
                      % os.getpid(), log)
        self.assertNotIn("FAKE_MAIN_ARGS", log)
        self.assertNotIn("Starting scraper run", log)
        # The other run's lock is left alone
        self.assertEqual((self.log_dir / "scraper.lock").read_text().strip(), str(os.getpid()))

    def test_pending_deploy_skips_run(self):
        # deploy.sh's worker is waiting to deploy: starting would only delay it
        self.log_dir.mkdir()
        pending = self.log_dir / "deploy.pending"
        pending.write_text("%d 2026-12-06T10:00:00Z\n" % os.getpid())
        log = self._run("--source", "ats")
        self.assertIn("Deploy pending (PID %d), skipping run (--source ats)." % os.getpid(), log)
        self.assertNotIn("FAKE_MAIN_ARGS", log)
        self.assertTrue(pending.exists())
        self.assertFalse((self.log_dir / "scraper.lock").exists())

    def test_stale_pending_deploy_is_removed(self):
        self.log_dir.mkdir()
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        pending = self.log_dir / "deploy.pending"
        pending.write_text("%d 2026-12-06T10:00:00Z\n" % dead.pid)
        log = self._run()
        self.assertIn("Stale deploy.pending found, removing.", log)
        self.assertIn("FAKE_MAIN_ARGS=[]", log)
        self.assertFalse(pending.exists())

    def test_stale_lock_is_replaced(self):
        self.log_dir.mkdir()
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        (self.log_dir / "scraper.lock").write_text("%d\n" % dead.pid)
        log = self._run("--source", "ats")
        self.assertIn("Stale lock file found, removing.", log)
        self.assertIn('FAKE_MAIN_ARGS=["--source", "ats"]', log)

    # --- the analysis phase has its own lock (analysis.lock) ---

    def test_analyze_phase_takes_its_own_lock_and_releases_it(self):
        log = self._run("--phase", "analyze")
        self.assertIn('FAKE_MAIN_ARGS=["--phase", "analyze"]', log)
        self.assertIn("FAKE_MAIN_LOCKS=analysis.lock\n", log)  # Not scraper.lock
        self.assertIn("- Starting scraper run (--phase analyze)\n", log)
        self.assertFalse((self.log_dir / "analysis.lock").exists())
        self.assertFalse((self.log_dir / "scraper.lock").exists())

    def test_phase_equals_form_also_uses_the_analysis_lock(self):
        log = self._run("--phase=analyze")
        self.assertIn("FAKE_MAIN_LOCKS=analysis.lock\n", log)

    def test_search_phase_and_default_use_the_scraper_lock(self):
        for args in (("--phase", "search"), ()):
            with self.subTest(args=args):
                log = self._run(*args)
                self.assertIn("FAKE_MAIN_LOCKS=scraper.lock\n", log)
                self.assertFalse((self.log_dir / "scraper.lock").exists())

    def test_analysis_runs_while_a_search_holds_the_scraper_lock(self):
        # The point of the split: a long search never blocks the analysis
        self.log_dir.mkdir()
        (self.log_dir / "scraper.lock").write_text("%d\n" % os.getpid())
        log = self._run("--phase", "analyze")
        self.assertIn("FAKE_MAIN_LOCKS=analysis.lock,scraper.lock\n", log)
        self.assertNotIn("skipping", log)
        self.assertEqual((self.log_dir / "scraper.lock").read_text().strip(), str(os.getpid()))

    def test_search_runs_while_the_analysis_holds_its_lock(self):
        # ... and a slow analysis never makes a search skip
        self.log_dir.mkdir()
        (self.log_dir / "analysis.lock").write_text("%d\n" % os.getpid())
        log = self._run("--phase", "search")
        self.assertIn('FAKE_MAIN_ARGS=["--phase", "search"]', log)
        self.assertNotIn("skipping", log)
        self.assertEqual((self.log_dir / "analysis.lock").read_text().strip(), str(os.getpid()))

    def test_a_running_analysis_makes_the_next_analysis_skip(self):
        self.log_dir.mkdir()
        (self.log_dir / "analysis.lock").write_text("%d\n" % os.getpid())
        log = self._run("--phase", "analyze")
        self.assertIn("Scraper already running (PID %d), skipping run (--phase analyze)."
                      % os.getpid(), log)
        self.assertNotIn("FAKE_MAIN_ARGS", log)

    def test_pending_deploy_skips_the_analysis_too(self):
        self.log_dir.mkdir()
        (self.log_dir / "deploy.pending").write_text("%d 2026-12-06T10:00:00Z\n" % os.getpid())
        log = self._run("--phase", "analyze")
        self.assertIn("Deploy pending (PID %d), skipping run (--phase analyze)." % os.getpid(), log)
        self.assertFalse((self.log_dir / "analysis.lock").exists())


if __name__ == "__main__":
    unittest.main()
