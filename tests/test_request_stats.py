"""request_stats: LinkedIn request / 429 / fetch-result counts per hour, and their metrics."""
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import requests

from config import env
from scraper.core.detail_scraper import DetailScraper
from scraper.core.keyword_matcher import KeywordMatcher
from scraper.core.scraper import JobScraper
from scraper.models.keyword_config import KeywordConfig
from utils.http_diagnostics import RequestStats
from utils.sqlite_storage import SQLiteStorage

FIXTURES = Path(__file__).resolve().parent / "fixtures"
JOB_URL = "https://www.linkedin.com/jobs/view/4000000001/"
HOUR = "2026-12-15T22:00:00Z"


def response(status=200, url=JOB_URL, content=b"<html></html>", headers=None):
    return mock.Mock(status_code=status, url=url, content=content, headers=headers or {},
                     raise_for_status=mock.Mock(side_effect=(
                         requests.HTTPError(str(status)) if status >= 400 else None)))


class StorageTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "jobs.db")
        with redirect_stdout(StringIO()):
            self.storage = SQLiteStorage(db_file=self.db_path)

    def rows(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return {(r["hour"], r["kind"]): dict(r)
                    for r in conn.execute("SELECT * FROM request_stats")}
        finally:
            conn.close()

    def totals(self, kind):
        """Column sums of one kind over every hour."""
        total = Counter()
        for (_, row_kind), row in self.rows().items():
            if row_kind == kind:
                total.update({k: v for k, v in row.items() if k not in ("hour", "kind")})
        return total


class TestRequestStats(unittest.TestCase):
    def setUp(self):
        self.stats = RequestStats("Detail requests", kind="detail")

    def test_record_counts_requests_and_429s(self):
        self.stats.record(response(200))
        with self.assertLogs("utils.http_diagnostics", level="INFO"):
            self.stats.record(response(429, headers={"Retry-After": "30"}))
        self.assertEqual((self.stats.requests, self.stats.rate_limited), (2, 1))
        self.assertEqual(self.stats.pending, Counter(requests=2, rate_limited=1))
        self.assertEqual(self.stats.retry_after, Counter({"30": 1}))

    def test_waits_and_results(self):
        self.stats.waited(60)
        self.stats.waited(60)
        self.stats.fetched("ok")
        self.stats.fetched("gave_up")
        self.assertEqual(self.stats.pending,
                         Counter(retry_wait_seconds=120, ok=1, gave_up=1))
        with self.assertRaises(ValueError):
            self.stats.fetched("bogus")

    def test_flush_writes_and_empties_pending(self):
        storage = mock.Mock()
        self.stats.fetched("ok")
        self.stats.flush(storage)
        storage.add_request_stats.assert_called_once_with("detail", {"ok": 1})
        self.assertEqual(self.stats.pending, Counter())
        self.stats.flush(storage)  # Nothing pending: no write
        self.assertEqual(storage.add_request_stats.call_count, 1)

    def test_no_kind_never_writes(self):
        stats = RequestStats("Requests")
        stats.fetched("ok")
        storage = mock.Mock()
        stats.flush(storage)
        storage.add_request_stats.assert_not_called()

    def test_failed_write_keeps_the_counts_and_does_not_raise(self):
        storage = mock.Mock()
        storage.add_request_stats.side_effect = sqlite3.OperationalError("database is locked")
        self.stats.fetched("ok")
        with self.assertLogs("utils.http_diagnostics", level="WARNING"):
            self.stats.flush(storage)
        self.assertEqual(self.stats.pending, Counter(ok=1))
        storage.add_request_stats.side_effect = None
        self.stats.fetched("ok")
        self.stats.flush(storage)
        storage.add_request_stats.assert_called_with("detail", {"ok": 2})


class TestAddRequestStats(StorageTestCase):
    def test_same_hour_and_kind_add_up(self):
        self.storage.add_request_stats("detail", {"requests": 3, "rate_limited": 1}, hour=HOUR)
        self.storage.add_request_stats("detail", {"requests": 2, "ok": 2,
                                                  "retry_wait_seconds": 60}, hour=HOUR)
        self.storage.add_request_stats("search", {"requests": 5}, hour=HOUR)
        rows = self.rows()
        detail = rows[(HOUR, "detail")]
        self.assertEqual((detail["requests"], detail["rate_limited"], detail["ok"],
                          detail["retry_wait_seconds"], detail["gave_up"]), (5, 1, 2, 60, 0))
        self.assertEqual(rows[(HOUR, "search")]["requests"], 5)

    def test_default_hour_is_the_current_utc_hour(self):
        with mock.patch("utils.sqlite_storage.utc_now_iso", return_value="2026-12-15T22:41:07Z"):
            self.storage.add_request_stats("detail", {"requests": 1})
        self.assertEqual(list(self.rows()), [(HOUR, "detail")])

    def test_unknown_column_is_refused(self):
        with self.assertRaises(ValueError):
            self.storage.add_request_stats("detail", {"requests = 0; --": 1})
        self.assertEqual(self.rows(), {})

    def test_all_zero_counts_write_nothing(self):
        self.storage.add_request_stats("detail", {"requests": 0})
        self.assertEqual(self.rows(), {})


class TestDetailScraperResults(StorageTestCase):
    def scrape(self, responses):
        scraper = DetailScraper()
        with mock.patch("scraper.core.detail_scraper.requests.Session.get",
                        side_effect=responses), \
                mock.patch("scraper.core.detail_scraper.time.sleep"), \
                mock.patch.object(scraper, "_apply_rate_limiting"), \
                redirect_stdout(StringIO()):
            details = scraper.scrape_job_details(JOB_URL)
        scraper.stats.flush(self.storage)
        return details, self.totals("detail")

    def test_ok_page(self):
        html = (FIXTURES / "job_easy_apply.html").read_bytes()
        details, totals = self.scrape([response(content=html)])
        self.assertIn("description", details)
        self.assertEqual((totals["requests"], totals["ok"], totals["rate_limited"]), (1, 1, 0))

    def test_closed_job(self):
        details, totals = self.scrape([response(
            url="https://www.linkedin.com/jobs/search?trk=expired_jd_redirect")])
        self.assertEqual(details, {"closed": True})
        self.assertEqual((totals["closed"], totals["ok"]), (1, 0))

    def test_429_then_ok_counts_one_fetch_and_the_wait(self):
        html = (FIXTURES / "job_easy_apply.html").read_bytes()
        _, totals = self.scrape([response(429), response(content=html)])
        self.assertEqual((totals["requests"], totals["rate_limited"], totals["ok"]), (2, 1, 1))
        self.assertEqual(totals["retry_wait_seconds"], env.RETRY_DELAY)

    def test_still_429_after_the_retries_is_gave_up(self):
        attempts = env.MAX_RETRIES + 1
        details, totals = self.scrape([response(429)] * attempts)
        self.assertIsNone(details)
        self.assertEqual((totals["requests"], totals["rate_limited"], totals["gave_up"],
                          totals["error"]), (attempts, attempts, 1, 0))
        self.assertEqual(totals["retry_wait_seconds"], env.MAX_RETRIES * env.RETRY_DELAY)

    def test_network_error(self):
        details, totals = self.scrape([requests.ConnectionError("down")])
        self.assertIsNone(details)
        self.assertEqual((totals["error"], totals["requests"]), (1, 0))


class TestSearchResults(StorageTestCase):
    def fetch(self, responses):
        scraper = JobScraper(sqlite_storage=self.storage)
        with mock.patch("scraper.core.scraper.requests.Session.get", side_effect=responses), \
                mock.patch("scraper.core.scraper.time.sleep"), \
                redirect_stdout(StringIO()):
            try:
                soup = scraper._get_page_content(JOB_URL, raise_errors=True)
            except requests.RequestException:
                soup = None
        scraper.stats.flush(self.storage)
        return soup, self.totals("search")

    def test_ok_page(self):
        soup, totals = self.fetch([response()])
        self.assertIsNotNone(soup)
        self.assertEqual((totals["requests"], totals["ok"]), (1, 1))

    def test_still_429_is_gave_up_not_error(self):
        attempts = env.MAX_RETRIES + 1
        with self.assertLogs("utils.http_diagnostics", level="INFO"), \
                self.assertLogs("scraper.core.scraper", level="WARNING"):
            soup, totals = self.fetch([response(429)] * attempts)
        self.assertIsNone(soup)
        self.assertEqual((totals["gave_up"], totals["error"], totals["rate_limited"]),
                         (1, 0, attempts))

    def test_http_error_is_error(self):
        _, totals = self.fetch([response(500)])
        self.assertEqual((totals["error"], totals["gave_up"], totals["ok"]), (1, 0, 0))


class TestAnalysisPassFlushes(StorageTestCase):
    def test_each_analyzed_job_writes_its_counts(self):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO job_searches (linkedin_job_id, title, company) VALUES (?, ?, ?)",
            [("4000000001", "Java Developer", "Acme"), ("4000000002", "QA Engineer", "Beta")])
        conn.commit()
        conn.close()
        matcher = KeywordMatcher(self.storage, KeywordConfig(keywords=["Java"]))

        def fake_scrape(url):
            matcher.detail_scraper.stats.fetched("ok")
            return {"description": "Java"}

        with mock.patch.object(matcher.detail_scraper, "scrape_job_details",
                               side_effect=fake_scrape), \
                mock.patch.object(self.storage, "add_request_stats",
                                  wraps=self.storage.add_request_stats) as add, \
                redirect_stdout(StringIO()), \
                self.assertLogs(level="INFO"):
            matcher.analyze_jobs()
        self.assertEqual(add.call_count, 2)  # Once per job, not only at the end
        self.assertEqual(self.totals("detail")["ok"], 2)


if __name__ == "__main__":
    unittest.main()
