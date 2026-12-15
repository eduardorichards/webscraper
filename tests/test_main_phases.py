"""Tests for main.py's --phase option: parsing and what run() calls."""
import contextlib
import io
import unittest
from unittest import mock

import main


def _argv_error(argv):
    with contextlib.redirect_stderr(io.StringIO()):
        return main.parse_args(argv)


class TestParseArgs(unittest.TestCase):

    def test_defaults(self):
        args = main.parse_args([])
        self.assertEqual((args.source, args.phase), ("linkedin", "all"))

    def test_phases(self):
        self.assertEqual(main.parse_args(["--phase", "search"]).phase, "search")
        self.assertEqual(main.parse_args(["--phase", "analyze"]).phase, "analyze")

    def test_phase_does_not_apply_to_ats(self):
        with self.assertRaises(SystemExit):
            _argv_error(["--source", "ats", "--phase", "search"])

    def test_unknown_phase_is_rejected(self):
        with self.assertRaises(SystemExit):
            _argv_error(["--phase", "bogus"])


class TestRun(unittest.TestCase):

    def setUp(self):
        self.parent = mock.Mock()
        for name in ("multiple_search", "analyze_keywords", "collect_ats_jobs"):
            patcher = mock.patch.object(main, name)
            self.parent.attach_mock(patcher.start(), name)
            self.addCleanup(patcher.stop)

    def _called(self):
        return [c[0] for c in self.parent.mock_calls]

    def test_all_searches_then_analyzes_everything_found_since_the_start(self):
        main.run(main.parse_args([]))
        self.assertEqual(self._called(), ["multiple_search", "analyze_keywords"])
        _, kwargs = self.parent.analyze_keywords.call_args
        self.assertTrue(kwargs["since"])
        self.assertNotIn("max_minutes", kwargs)  # The old hourly run is not limited

    def test_search_only(self):
        main.run(main.parse_args(["--phase", "search"]))
        self.assertEqual(self._called(), ["multiple_search"])

    def test_analyze_only_with_the_time_budget(self):
        with mock.patch.object(main, "ANALYSIS_MAX_MINUTES", 30):
            main.run(main.parse_args(["--phase", "analyze"]))
        self.assertEqual(self._called(), ["analyze_keywords"])
        self.parent.analyze_keywords.assert_called_once_with(
            max_minutes=30, should_stop=main.deploy_pending_reason)

    def test_analyze_with_budget_zero_is_unlimited(self):
        with mock.patch.object(main, "ANALYSIS_MAX_MINUTES", 0):
            main.run(main.parse_args(["--phase", "analyze"]))
        self.parent.analyze_keywords.assert_called_once_with(
            max_minutes=None, should_stop=main.deploy_pending_reason)

    def test_ats_only(self):
        main.run(main.parse_args(["--source", "ats"]))
        self.assertEqual(self._called(), ["collect_ats_jobs"])


if __name__ == "__main__":
    unittest.main()
