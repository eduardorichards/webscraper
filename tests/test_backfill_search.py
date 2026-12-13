"""Tests for scripts/backfill_search.py (no HTTP: the pipeline functions are mocked)."""

import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from scripts import backfill_search
from scripts.backfill_search import build_templates, wait_for_lock

TEMPLATES = [{"name": "Java AR", "keywords": "Java", "location": "Argentina",
              "time_posted": "2h", "max_results": 250},
             {"name": "Python AR", "keywords": "Python", "location": "Argentina",
              "time_posted": "2h", "max_results": 250}]


class BackfillSearchTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.logs.mkdir()
        self.lock = self.logs / "scraper.lock"
        self.pending = self.logs / "deploy.pending"

        patches = {
            "setup_logging": mock.patch.object(backfill_search.pipeline, "setup_logging"),
            "multiple_search": mock.patch.object(backfill_search.pipeline, "multiple_search"),
            "analyze": mock.patch.object(backfill_search.pipeline, "analyze_keywords"),
            "scraper": mock.patch.object(backfill_search, "JobScraper"),
            "templates": mock.patch.object(backfill_search, "SEARCH_TEMPLATES", TEMPLATES),
            "signal": mock.patch.object(backfill_search.signal, "signal"),
        }
        self.mocks = {}
        for name, patcher in patches.items():
            self.mocks[name] = patcher.start()
            self.addCleanup(patcher.stop)
        # What the lock looks like while the search runs
        self.lock_during_run = []
        self.mocks["multiple_search"].side_effect = (
            lambda *a, **k: self.lock_during_run.append(
                self.lock.read_text().strip() if self.lock.exists() else None))

    def _run(self, *args, sleep=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = backfill_search.main(list(args), lock_path=self.lock,
                                        sleep=sleep or (lambda seconds: None))
        return code, out.getvalue()


class TestRun(BackfillSearchTest):

    def test_runs_every_template_with_the_window_pages_and_results(self):
        code, _ = self._run("--since", "1m", "--max-pages", "30", "--max-results", "400")
        self.assertEqual(code, 0)

        self.mocks["scraper"].assert_called_once_with(max_pages=30)
        args, kwargs = self.mocks["multiple_search"].call_args
        self.assertEqual([t["name"] for t in args[0]], ["Java AR", "Python AR"])
        self.assertTrue(all(t["time_posted"] == "1m" and t["max_results"] == 400
                            for t in args[0]))
        self.assertIs(kwargs["scraper"], self.mocks["scraper"].return_value)
        # The analysis covers what this run found
        self.assertRegex(self.mocks["analyze"].call_args[1]["since"],
                         r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(TEMPLATES[0]["time_posted"], "2h")  # Shared templates not mutated

    def test_defaults_match_the_old_adhoc_script(self):
        self._run()
        args, _ = self.mocks["multiple_search"].call_args
        self.assertTrue(all(t["time_posted"] == "1w" and t["max_results"] == 500
                            for t in args[0]))
        self.mocks["scraper"].assert_called_once_with(max_pages=45)

    def test_holds_the_scraper_lock_during_the_run_and_releases_it(self):
        code, _ = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(self.lock_during_run, [str(os.getpid())])
        self.assertFalse(self.lock.exists())

    def test_releases_the_lock_and_fails_when_the_search_raises(self):
        self.mocks["multiple_search"].side_effect = RuntimeError("blocked by LinkedIn")
        code, _ = self._run()
        self.assertEqual(code, 1)
        self.assertFalse(self.lock.exists())
        self.mocks["analyze"].assert_not_called()

    def test_releases_the_lock_on_an_interrupt(self):
        self.mocks["multiple_search"].side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self._run()
        self.assertFalse(self.lock.exists())

    def test_never_removes_a_lock_that_is_not_its_own(self):
        def steal_lock(*args, **kwargs):
            self.lock.write_text("1\n")  # Someone else owns it now (PID 1 is alive)
        self.mocks["multiple_search"].side_effect = steal_lock
        self._run()
        self.assertEqual(self.lock.read_text().strip(), "1")

    def test_dry_run_touches_nothing(self):
        code, out = self._run("--dry-run", "--max-pages", "10")
        self.assertEqual(code, 0)
        self.assertIn("2 searches, last 1w, up to 10 pages and 500 results each", out)
        self.assertIn("at most 20 search requests", out)
        self.assertIn("- Java AR", out)
        self.assertFalse(self.lock.exists())
        self.mocks["multiple_search"].assert_not_called()
        self.mocks["scraper"].assert_not_called()

    def test_sigterm_is_turned_into_an_exit_so_the_lock_is_released(self):
        self._run()
        signum, handler = self.mocks["signal"].call_args[0]
        self.assertEqual(signum, backfill_search.signal.SIGTERM)
        with self.assertRaises(SystemExit):
            handler(signum, None)


class TestWaiting(BackfillSearchTest):

    def test_waits_for_a_running_scraper(self):
        self.lock.write_text("%d\n" % os.getpid())  # A live scraper
        calls = []

        def sleep(seconds):
            calls.append(seconds)
            if len(calls) == 2:
                self.lock.unlink()  # The scraper finished

        code, _ = self._run("--poll", "5", sleep=sleep)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [5.0, 5.0])
        self.assertEqual(self.lock_during_run, [str(os.getpid())])

    def test_waits_for_a_pending_deploy_even_when_the_lock_is_free(self):
        self.pending.write_text("%d 2026-12-06T10:00:00Z\n" % os.getpid())
        calls = []

        def sleep(seconds):
            calls.append(seconds)
            self.pending.unlink()  # The deploy is done

        code, _ = self._run(sleep=sleep)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.lock_during_run, [str(os.getpid())])

    def test_a_stale_pending_file_does_not_block(self):
        self.pending.write_text("999999999 2026-12-06T10:00:00Z\n")  # No such process
        with mock.patch("scripts.backfill_apply_type._pid_alive", return_value=False):
            code, _ = self._run(sleep=lambda s: self.fail("should not wait"))
        self.assertEqual(code, 0)

    def test_a_deploy_that_queues_just_after_we_took_the_lock_goes_first(self):
        # Looks: free, then (lock taken) a deploy appears, then gone, gone
        states = iter([None, os.getpid(), None, None])
        taken = []

        def fake_pending(lock_path):
            value = next(states)
            if value is not None:
                taken.append(self.lock.exists())  # We had the lock when it appeared
            return value

        with mock.patch.object(backfill_search, "deploy_pending_pid", fake_pending):
            code, _ = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(taken, [True])  # We let go of it and waited
        self.assertEqual(self.lock_during_run, [str(os.getpid())])

    def test_no_wait_exits_when_the_lock_is_held(self):
        self.lock.write_text("%d\n" % os.getpid())
        code, _ = self._run("--no-wait", sleep=lambda s: self.fail("should not wait"))
        self.assertEqual(code, 1)
        self.mocks["multiple_search"].assert_not_called()
        self.assertEqual(self.lock.read_text().strip(), str(os.getpid()))  # Untouched

    def test_no_wait_exits_when_a_deploy_is_pending(self):
        self.pending.write_text("%d 2026-12-06T10:00:00Z\n" % os.getpid())
        code, _ = self._run("--no-wait")
        self.assertEqual(code, 1)
        self.mocks["multiple_search"].assert_not_called()
        self.assertFalse(self.lock.exists())

    def test_wait_for_lock_logs_each_reason_once(self):
        self.lock.write_text("%d\n" % os.getpid())
        calls = []

        def sleep(seconds):
            calls.append(seconds)
            if len(calls) == 3:
                self.lock.unlink()

        with self.assertLogs(backfill_search.logger, "INFO") as logs:
            self.assertTrue(wait_for_lock(self.lock, poll=1, sleep=sleep))
        self.assertEqual(len([m for m in logs.output if "Waiting" in m]), 1)
        self.lock.unlink()


    def test_wait_for_lock_needs_the_analysis_lock_too(self):
        analysis = self.logs / "analysis.lock"
        analysis.write_text("%d\n" % os.getpid())
        with self.assertLogs(backfill_search.logger, "ERROR"):
            self.assertFalse(wait_for_lock(self.lock, wait=False))
        self.assertFalse(self.lock.exists())  # Gave back the scraper lock
        analysis.unlink()
        self.assertTrue(wait_for_lock(self.lock, wait=False))
        self.assertTrue(self.lock.exists() and analysis.exists())
        backfill_search.release_both(self.lock)
        self.assertFalse(self.lock.exists() or analysis.exists())


class TestArgsAndTemplates(unittest.TestCase):

    def _error(self, *args):
        with redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit) as ctx:
            backfill_search.parse_args(list(args))
        self.assertEqual(ctx.exception.code, 2)
        return err.getvalue()

    def test_invalid_values_are_rejected(self):
        self.assertIn("invalid choice", self._error("--since", "5y"))
        self.assertIn("1-100", self._error("--max-pages", "0"))
        self.assertIn("1-100", self._error("--max-pages", "101"))
        self.assertIn("not a number", self._error("--max-pages", "many"))
        self.assertIn("at least 1", self._error("--max-results", "0"))

    def test_defaults(self):
        args = backfill_search.parse_args([])
        self.assertEqual((args.since, args.max_pages, args.max_results), ("1w", 45, 500))
        self.assertFalse(args.no_wait)

    def test_real_templates_are_all_kept(self):
        from config.settings import SEARCH_TEMPLATES
        templates = build_templates("1w", 500, SEARCH_TEMPLATES)
        self.assertEqual(len(templates), len(SEARCH_TEMPLATES))
        self.assertEqual({t["time_posted"] for t in templates}, {"1w"})


if __name__ == "__main__":
    unittest.main()
