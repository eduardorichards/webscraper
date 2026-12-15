"""KeywordMatcher.analyze_jobs(max_minutes=...): stop before the next job when the
time budget is used up; the rest is picked up by the next pass."""
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from scraper.core.keyword_matcher import KeywordMatcher
from scraper.models.keyword_config import KeywordConfig


def _matcher(job_count):
    storage = mock.Mock()
    storage.get_jobs_without_analysis.return_value = [
        {"linkedin_job_id": "40000000%02d" % i, "title": "Job %d" % i}
        for i in range(job_count)]
    storage.count_skipped_aggregator_jobs.return_value = 0
    matcher = KeywordMatcher(storage, KeywordConfig(keywords=["Java"]))
    matcher.detail_scraper = mock.Mock()
    matcher.detail_scraper.scrape_job_details.return_value = None  # A failed fetch
    return matcher, storage


class TestAnalysisBudget(unittest.TestCase):

    def _analyze(self, matcher, clock, **kwargs):
        with mock.patch("scraper.core.keyword_matcher.time.monotonic", side_effect=clock), \
                redirect_stdout(StringIO()), \
                self.assertLogs("scraper.core.keyword_matcher", "INFO") as logs:
            results = matcher.analyze_jobs(**kwargs)
        return results, logs.output

    def test_stops_before_the_next_job_when_the_budget_is_used_up(self):
        matcher, storage = _matcher(5)
        # 1st call sets the deadline (1 min = 60 s); then one reading per job
        clock = iter([0.0, 10.0, 20.0, 61.0, 100.0, 200.0])
        results, logs = self._analyze(matcher, lambda: next(clock), max_minutes=1)
        self.assertEqual(len(results), 2)
        self.assertEqual(matcher.detail_scraper.scrape_job_details.call_count, 2)
        self.assertEqual(storage.save_job_analysis.call_count, 2)
        self.assertTrue(any("time budget (1 min) reached: 2 of 5 jobs done" in m for m in logs))

    def test_no_budget_analyzes_everything(self):
        matcher, storage = _matcher(3)
        with redirect_stdout(StringIO()), \
                self.assertLogs("scraper.core.keyword_matcher", "INFO"):
            results = matcher.analyze_jobs()
        self.assertEqual(len(results), 3)

    def test_budget_not_reached_analyzes_everything(self):
        matcher, _ = _matcher(3)
        clock = iter([0.0, 1.0, 2.0, 3.0])
        results, logs = self._analyze(matcher, lambda: next(clock), max_minutes=45)
        self.assertEqual(len(results), 3)
        self.assertFalse(any("time budget" in m for m in logs))


class TestAnalysisYields(unittest.TestCase):
    """A pass stops before its next job when should_stop() gives a reason."""

    def test_stops_with_the_reason_and_keeps_what_was_saved(self):
        matcher, storage = _matcher(5)
        reasons = iter([None, None, "deploy pending (PID 7)", "never reached"])
        with redirect_stdout(StringIO()), \
                self.assertLogs("scraper.core.keyword_matcher", "INFO") as logs:
            results = matcher.analyze_jobs(should_stop=lambda: next(reasons))
        self.assertEqual(len(results), 2)
        self.assertEqual(storage.save_job_analysis.call_count, 2)
        self.assertTrue(any("Analysis stopped (deploy pending (PID 7)): 2 of 5 jobs done" in m
                            for m in logs.output))

    def test_checked_before_the_first_job(self):
        matcher, storage = _matcher(3)
        with redirect_stdout(StringIO()), \
                self.assertLogs("scraper.core.keyword_matcher", "INFO"):
            results = matcher.analyze_jobs(should_stop=lambda: "deploy pending (PID 7)")
        self.assertEqual(results, [])
        matcher.detail_scraper.scrape_job_details.assert_not_called()

    def test_none_means_keep_going(self):
        matcher, _ = _matcher(3)
        with redirect_stdout(StringIO()), \
                self.assertLogs("scraper.core.keyword_matcher", "INFO"):
            results = matcher.analyze_jobs(should_stop=lambda: None)
        self.assertEqual(len(results), 3)


if __name__ == "__main__":
    unittest.main()
