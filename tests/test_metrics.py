"""/metrics: access rules, values derived from the database, caching, HTTP metrics."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from prometheus_client.parser import text_string_to_metric_families

import web_app
from config import env
from utils import metrics
from utils.sqlite_storage import SQLiteStorage


def parse(text):
    """{(sample name, frozenset(labels)): value} of an exposition text."""
    samples = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            samples[(sample.name, frozenset(sample.labels.items()))] = sample.value
    return samples


def value(samples, name, **labels):
    return samples[(name, frozenset(labels.items()))]


class TestAccessRules(unittest.TestCase):
    def test_allowed_sources(self):
        for address in ("127.0.0.1", "::1", "100.114.98.41", "fd7a:115c:a1e0::ec01:9ba5",
                        "fd7a:115c:a1e0::1%tailscale0"):
            self.assertTrue(metrics.metrics_request_allowed(address, {}), address)

    def test_denied_sources(self):
        for address in ("192.168.1.4", "8.8.8.8", "100.128.0.1", "", None, "not-an-ip"):
            self.assertFalse(metrics.metrics_request_allowed(address, {}), address)

    def test_proxy_headers_deny_even_a_local_source(self):
        for header in ("X-Forwarded-For", "Cf-Connecting-Ip", "X-Real-Ip", "Forwarded"):
            self.assertFalse(
                metrics.metrics_request_allowed("127.0.0.1", {header: "203.0.113.9"}), header)


class MetricsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "jobs.db")
        self.log_dir = Path(self.tmp.name)
        with redirect_stdout(StringIO()):
            SQLiteStorage(db_file=self.db_path)
        for name, new in (("DB_PATH", self.db_path), ("LOG_DIR", self.log_dir)):
            patcher = mock.patch.object(env, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = web_app.app.test_client()

    def sql(self, statement, params=()):
        conn = sqlite3.connect(self.db_path)
        conn.execute(statement, params)
        conn.commit()
        conn.close()

    def add_run(self, name, status, found=10, new=2, hit=0, started="2026-12-15T10:00:00Z",
                finished="2026-12-15T10:01:00Z"):
        self.sql("INSERT INTO search_runs (template_name, started_at, finished_at, status,"
                 " jobs_found, new_jobs, hit_page_limit) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (name, started, finished, status, found, new, hit))

    def scrape(self, address="127.0.0.1", headers=None):
        response = self.client.get("/metrics", environ_base={"REMOTE_ADDR": address},
                                   headers=headers or {})
        return response

    def samples(self):
        response = self.scrape()
        self.assertEqual(response.status_code, 200)
        return parse(response.get_data(as_text=True))


class TestEndpoint(MetricsTestCase):
    def test_local_client_gets_prometheus_text(self):
        response = self.scrape()
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response.content_type)

    def test_other_clients_get_404(self):
        self.assertEqual(self.scrape("192.168.1.4").status_code, 404)
        self.assertEqual(self.scrape(headers={"X-Forwarded-For": "203.0.113.9"}).status_code, 404)

    def test_empty_database_still_exposes_the_basics(self):
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_collect_errors"), 0)
        self.assertEqual(value(samples, "jobscraper_jobs"), 0)
        self.assertEqual(value(samples, "jobscraper_schema_version"),
                         SQLiteStorage(db_file=self.db_path).schema_version())

    def test_missing_database_reports_an_error_instead_of_failing(self):
        os.remove(self.db_path)
        with self.assertLogs(metrics.logger, level="ERROR"):
            samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_collect_errors"), 1)


class TestRunMetrics(MetricsTestCase):
    def setUp(self):
        super().setUp()
        self.add_run("Java AR", "ok", found=10, new=3, hit=1)
        self.add_run("Java AR", "ok", found=20, new=4)
        self.add_run("Java LATAM", "error", found=0, new=0)
        self.add_run("Python AR", "ok", found=5, new=1)
        self.add_run("ats:greenhouse:acme", "ok", found=30, new=5)
        self.add_run("Backend AR", None, found=0, new=0, finished=None)

    def test_counters_by_source_and_status(self):
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_search_runs_total",
                               source="linkedin", status="ok"), 3)
        self.assertEqual(value(samples, "jobscraper_search_runs_total",
                               source="linkedin", status="error"), 1)
        self.assertEqual(value(samples, "jobscraper_search_runs_total",
                               source="linkedin", status="unfinished"), 1)
        self.assertEqual(value(samples, "jobscraper_search_runs_total",
                               source="ats", status="ok"), 1)

    def test_totals_by_source(self):
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_search_jobs_found_total",
                               source="linkedin"), 35)
        self.assertEqual(value(samples, "jobscraper_search_new_jobs_total",
                               source="linkedin"), 8)
        self.assertEqual(value(samples, "jobscraper_search_new_jobs_total", source="ats"), 5)
        self.assertEqual(value(samples, "jobscraper_search_page_limit_hits_total",
                               source="linkedin"), 1)
        self.assertEqual(value(samples, "jobscraper_search_run_seconds_total",
                               source="linkedin"), 60 * 4)  # Four finished runs, 1 min each

    def test_per_template_counters_only_count_ok_linkedin_runs(self):
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_template_runs_total", template="Java AR"), 2)
        self.assertEqual(value(samples, "jobscraper_template_new_jobs_total",
                               template="Java AR"), 7)
        self.assertNotIn(("jobscraper_template_runs_total",
                          frozenset({("template", "Java LATAM")})), samples)
        self.assertNotIn(("jobscraper_template_runs_total",
                          frozenset({("template", "ats:greenhouse:acme")})), samples)

    def test_last_ok_run_per_source(self):
        self.add_run("Java AR", "ok", finished="2026-12-15T11:30:00Z")
        samples = self.samples()
        expected = datetime(2026, 12, 15, 11, 30, tzinfo=timezone.utc).timestamp()
        self.assertEqual(value(samples, "jobscraper_last_ok_run_timestamp_seconds",
                               source="linkedin"), expected)
        self.assertIn("jobscraper_last_ok_run_timestamp_seconds",
                      {name for name, _ in samples})

    def test_job_count(self):
        self.sql("INSERT INTO job_posts (linkedin_job_id, date_time) VALUES ('1', 'x')")
        self.assertEqual(value(self.samples(), "jobscraper_jobs"), 1)

    def test_no_skipped_jobs(self):
        self.assertEqual(value(self.samples(), "jobscraper_skipped_jobs"), 0)

    def test_skipped_jobs_count(self):
        self.sql("INSERT INTO skipped_jobs (linkedin_job_id, reason, skipped_at)"
                 " VALUES ('4000000001', 'sales', '2026-12-15T10:00:00Z')")
        self.assertEqual(value(self.samples(), "jobscraper_skipped_jobs"), 1)


class TestQueueStats(MetricsTestCase):
    def add_hit(self, job_id, title, company, scraped_at):
        self.sql("INSERT INTO job_searches (linkedin_job_id, title, company, scraped_at)"
                 " VALUES (?, ?, ?, ?)", (job_id, title, company, scraped_at))

    def test_counts_what_the_analysis_would_fetch(self):
        self.add_hit("1000000001", "Dev", "Acme", "2026-12-01T10:00:00Z")
        self.add_hit("1000000001", "Dev", "Acme", "2026-12-02T10:00:00Z")  # Same job, 2nd hit
        self.add_hit("1000000002", "Dev", "Acme", "2026-12-03T10:00:00Z")
        self.add_hit("1000000003", "Dev", "Acme", "2026-12-04T10:00:00Z")  # 3rd of the pair: skipped
        self.add_hit("1000000004", "Other", "Acme", "2026-12-05T10:00:00Z")
        self.sql("INSERT INTO job_posts (linkedin_job_id, date_time) VALUES ('1000000004', 'x')")
        self.sql("INSERT INTO aggregator_companies (company, category) VALUES ('Board', 'job_board')")
        self.add_hit("1000000005", "Dev", "Board", "2026-12-06T10:00:00Z")  # Aggregator
        self.add_hit("greenhouse:acme:9", "Dev", "Acme", "2026-12-07T10:00:00Z")  # ATS key

        pending, oldest = SQLiteStorage.queue_stats(self.db_path)
        self.assertEqual(pending, 2)
        self.assertEqual(oldest, datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp())

        # Same numbers as the real queue
        storage = SQLiteStorage(db_file=self.db_path)
        self.assertEqual(len(storage.get_jobs_without_analysis()), pending)

    def test_empty_queue(self):
        self.assertEqual(SQLiteStorage.queue_stats(self.db_path), (0, None))
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_analysis_queue_jobs"), 0)
        self.assertEqual(value(samples, "jobscraper_analysis_queue_oldest_timestamp_seconds"), 0)

    def test_exposed_as_gauges(self):
        self.add_hit("1000000001", "Dev", "Acme", "2026-12-01T10:00:00Z")
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_analysis_queue_jobs"), 1)
        self.assertEqual(value(samples, "jobscraper_analysis_queue_oldest_timestamp_seconds"),
                         datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp())


class TestLinkedInRequestMetrics(MetricsTestCase):
    def test_request_stats_summed_over_hours_by_kind_and_result(self):
        storage = SQLiteStorage(db_file=self.db_path)
        storage.add_request_stats("detail", {"requests": 10, "rate_limited": 3, "ok": 6,
                                             "gave_up": 1, "retry_wait_seconds": 180},
                                  hour="2026-12-15T22:00:00Z")
        storage.add_request_stats("detail", {"requests": 2, "ok": 2},
                                  hour="2026-12-15T23:00:00Z")
        storage.add_request_stats("search", {"requests": 4, "ok": 4},
                                  hour="2026-12-15T22:00:00Z")
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_linkedin_requests_total", kind="detail"), 12)
        self.assertEqual(value(samples, "jobscraper_linkedin_requests_total", kind="search"), 4)
        self.assertEqual(
            value(samples, "jobscraper_linkedin_rate_limited_total", kind="detail"), 3)
        self.assertEqual(
            value(samples, "jobscraper_linkedin_retry_wait_seconds_total", kind="detail"), 180)
        for result, expected in (("ok", 8), ("gave_up", 1), ("closed", 0), ("error", 0)):
            self.assertEqual(value(samples, "jobscraper_linkedin_fetches_total",
                                   kind="detail", result=result), expected, result)

    def test_no_requests_yet_exposes_no_series(self):
        names = {name for name, _ in self.samples()}
        self.assertNotIn("jobscraper_linkedin_requests_total", names)


class TestFilesAndLocks(MetricsTestCase):
    def test_database_size_and_wal(self):
        samples = self.samples()
        self.assertGreater(value(samples, "jobscraper_db_size_bytes", file="db"), 0)
        self.assertEqual(value(samples, "jobscraper_db_size_bytes", file="wal") >= 0, True)

    def test_locks(self):
        samples = self.samples()
        self.assertEqual(value(samples, "jobscraper_lock_held", lock="scraper"), 0)
        self.assertEqual(value(samples, "jobscraper_deploy_pending"), 0)
        (self.log_dir / "scraper.lock").write_text(f"{os.getpid()}\n")
        (self.log_dir / "analysis.lock").write_text("2147483646\n")  # Not running
        (self.log_dir / "deploy.pending").write_text(f"{os.getpid()} 2026-12-15T10:00:00Z\n")
        collector = metrics.ScraperCollector(self.db_path, self.log_dir)
        families = {f.name: f for f in collector.collect()}
        held = {s.labels["lock"]: s.value for s in families["jobscraper_lock_held"].samples}
        self.assertEqual(held, {"scraper": 1, "analysis": 0})
        self.assertEqual(families["jobscraper_deploy_pending"].samples[0].value, 1)


class TestCaching(MetricsTestCase):
    def test_database_is_read_once_per_cache_window(self):
        now = [1000.0]
        collector = metrics.ScraperCollector(self.db_path, self.log_dir, clock=lambda: now[0])
        with mock.patch.object(collector, "_read_db", wraps=collector._read_db) as read:
            list(collector.collect())
            list(collector.collect())
            self.assertEqual(read.call_count, 1)
            now[0] += metrics.CACHE_SECONDS + 1
            list(collector.collect())
            self.assertEqual(read.call_count, 2)

    def test_queue_is_cached_longer_than_the_cheap_queries(self):
        now = [1000.0]
        collector = metrics.ScraperCollector(self.db_path, self.log_dir, clock=lambda: now[0])
        with mock.patch.object(collector, "_read_queue", wraps=collector._read_queue) as read:
            list(collector.collect())
            now[0] += metrics.CACHE_SECONDS + 1
            list(collector.collect())
            self.assertEqual(read.call_count, 1)
            now[0] += metrics.QUEUE_CACHE_SECONDS
            list(collector.collect())
            self.assertEqual(read.call_count, 2)

    def test_failure_keeps_the_last_good_values_and_flags_the_error(self):
        self.add_run("Java AR", "ok")
        now = [1000.0]
        collector = metrics.ScraperCollector(self.db_path, self.log_dir, clock=lambda: now[0])
        list(collector.collect())
        now[0] += metrics.CACHE_SECONDS + 1
        with mock.patch.object(collector, "_read_db", side_effect=sqlite3.OperationalError("locked")):
            with self.assertLogs(metrics.logger, level="ERROR"):
                families = {f.name: f for f in collector.collect()}
        self.assertEqual(families["jobscraper_collect_errors"].samples[0].value, 1)
        self.assertIn("jobscraper_search_runs", families)  # Stale, not missing


class TestHttpMetrics(MetricsTestCase):
    def test_requests_are_counted_and_timed_by_route(self):
        self.client.get("/healthz")
        self.client.get("/healthz")
        self.client.get("/no-such-page")
        samples = self.samples()
        self.assertGreaterEqual(value(samples, "jobscraper_http_requests_total",
                                      method="GET", route="/healthz", status="200"), 2)
        self.assertEqual(value(samples, "jobscraper_http_requests_total",
                               method="GET", route="unmatched", status="404"), 1)
        self.assertGreaterEqual(value(samples, "jobscraper_http_request_duration_seconds_count",
                                      route="/healthz"), 2)


if __name__ == "__main__":
    unittest.main()
