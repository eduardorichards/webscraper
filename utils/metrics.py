"""Prometheus metrics for the web app's /metrics endpoint.

Two kinds of metrics:
- HTTP metrics of the web app itself (request count and latency per route).
- Scraper metrics derived from the SQLite database, read-only. The scraper runs from cron
  (minutes, not a long-lived process), so Prometheus can't scrape it; the database already
  records what it did (`search_runs`, `job_posts`), so the totals are read from there. They
  are counters of rows that are never deleted, so a missed scrape loses no counts.

The database queries are cached (CACHE_SECONDS; the analysis queue, which scans the whole
`job_searches` table, QUEUE_CACHE_SECONDS) so a scrape every few seconds costs nothing.
A failing query keeps the last good values and sets `jobscraper_collect_errors` to 1.

/metrics is only for this machine and the tailnet: see `metrics_request_allowed()`.
"""
import ipaddress
import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from prometheus_client import CollectorRegistry, Counter, Histogram, ProcessCollector
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

from utils import db_migrations
from utils.http_diagnostics import FETCH_RESULTS, STAT_FIELDS
from utils.process_locks import live_pid
from utils.sqlite_storage import SQLiteStorage

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30
QUEUE_CACHE_SECONDS = 300
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Allowed clients of /metrics: this machine and Tailscale (CGNAT range + its IPv6 prefix)
ALLOWED_NETWORKS = [ipaddress.ip_network(n) for n in
                    ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")]
# Headers a reverse proxy / tunnel adds: a request with one came from outside, even
# though its source address is local
PROXY_HEADERS = ("X-Forwarded-For", "X-Real-Ip", "Forwarded", "Cf-Connecting-Ip")

RUNS_QUERY = """
    SELECT CASE WHEN template_name LIKE 'ats:%' THEN 'ats' ELSE 'linkedin' END,
           COALESCE(status, 'unfinished'),
           COUNT(*),
           COALESCE(SUM(jobs_found), 0),
           COALESCE(SUM(new_jobs), 0),
           COALESCE(SUM(hit_page_limit), 0),
           COALESCE(SUM(MAX(0, strftime('%s', finished_at) - strftime('%s', started_at))), 0)
    FROM search_runs GROUP BY 1, 2
"""
TEMPLATES_QUERY = """
    SELECT template_name, COUNT(*), COALESCE(SUM(new_jobs), 0), COALESCE(SUM(hit_page_limit), 0)
    FROM search_runs WHERE template_name NOT LIKE 'ats:%' AND status = 'ok'
    GROUP BY template_name
"""
LAST_OK_QUERY = """
    SELECT CASE WHEN template_name LIKE 'ats:%' THEN 'ats' ELSE 'linkedin' END, MAX(finished_at)
    FROM search_runs WHERE status = 'ok' AND finished_at IS NOT NULL GROUP BY 1
"""

# LinkedIn requests by kind (search | detail), from the hourly buckets
REQUESTS_QUERY = (
    "SELECT kind, " + ", ".join("COALESCE(SUM(%s), 0)" % c for c in STAT_FIELDS)
    + " FROM request_stats GROUP BY kind"
)


def metrics_request_allowed(remote_addr, headers):
    """True for a request from this machine or the tailnet that no proxy relayed."""
    if any(headers.get(name) for name in PROXY_HEADERS):
        return False
    try:
        address = ipaddress.ip_address((remote_addr or "").split("%")[0])
    except ValueError:
        return False
    return any(address in network for network in ALLOWED_NETWORKS)


def parse_utc_seconds(value):
    """Unix seconds of a stored UTC timestamp, or None."""
    try:
        return datetime.strptime(value, TIMESTAMP_FORMAT).replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def lock_held(path):
    """1 if the lock file names a running process (run_scraper.sh's `<pid>` format)."""
    return int(live_pid(path) is not None)


class ScraperCollector:
    """Custom collector: reads the database (and lock files) at scrape time, cached."""

    def __init__(self, db_file, log_dir, clock=time.time):
        self.db_file = Path(db_file)
        self.log_dir = Path(log_dir)
        self.clock = clock
        self._lock = threading.Lock()
        self._db = None       # (taken_at, data) of the cheap queries
        self._queue = None    # (taken_at, (pending, oldest_seconds)) of the queue query
        self.errors = 0

    def describe(self):
        """No fixed names: stops the registry from collecting (reading the database)
        when the collector is registered."""
        return []

    # --- reading -----------------------------------------------------------

    def _connect(self):
        uri = self.db_file.resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=5)

    def _read_db(self):
        conn = self._connect()
        try:
            data = {
                "runs": conn.execute(RUNS_QUERY).fetchall(),
                "templates": conn.execute(TEMPLATES_QUERY).fetchall(),
                "last_ok": dict(conn.execute(LAST_OK_QUERY).fetchall()),
                "jobs": conn.execute("SELECT COUNT(*) FROM job_posts").fetchone()[0],
                "schema": db_migrations.applied_version(conn),
                "skipped": conn.execute("SELECT COUNT(*) FROM skipped_jobs").fetchone()[0],
                "requests": conn.execute(REQUESTS_QUERY).fetchall(),
            }
        finally:
            conn.close()
        return data

    def _read_queue(self):
        return SQLiteStorage.queue_stats(self.db_file)

    def _cached(self, slot, ttl, reader):
        """Value of `reader`, re-read when older than `ttl`; the last good one on errors."""
        now = self.clock()
        cached = getattr(self, slot)
        if cached is not None and now - cached[0] < ttl:
            return cached[1]
        try:
            value = reader()
        except Exception:  # Locked, missing table, unreadable file...
            logger.exception("Metrics: could not read %s", self.db_file)
            self.errors = 1
            return cached[1] if cached else None
        setattr(self, slot, (now, value))
        return value

    # --- exposition --------------------------------------------------------

    @staticmethod
    def _request_metrics(rows):
        """Counters of the request_stats rows (one per kind, columns in STAT_FIELDS)."""
        sent = CounterMetricFamily(
            "jobscraper_linkedin_requests", "Requests sent to LinkedIn, retries included",
            labels=["kind"])
        limited = CounterMetricFamily(
            "jobscraper_linkedin_rate_limited", "LinkedIn answers with HTTP 429",
            labels=["kind"])
        waited = CounterMetricFamily(
            "jobscraper_linkedin_retry_wait_seconds", "Time slept before retrying a 429",
            labels=["kind"])
        fetches = CounterMetricFamily(
            "jobscraper_linkedin_fetches",
            "LinkedIn pages fetched (retries counted once), by how they ended: ok, closed "
            "(job expired), gave_up (still 429 after the retries), error",
            labels=["kind", "result"])
        for row in rows:
            kind, values = row[0], dict(zip(STAT_FIELDS, row[1:]))
            sent.add_metric([kind], values["requests"])
            limited.add_metric([kind], values["rate_limited"])
            waited.add_metric([kind], values["retry_wait_seconds"])
            for result in FETCH_RESULTS:
                fetches.add_metric([kind, result], values[result])
        return sent, limited, waited, fetches

    def collect(self):
        with self._lock:
            self.errors = 0
            data = self._cached("_db", CACHE_SECONDS, self._read_db)
            queue = self._cached("_queue", QUEUE_CACHE_SECONDS, self._read_queue)
            errors = self.errors

        yield GaugeMetricFamily(
            "jobscraper_collect_errors",
            "1 if the last read of the database failed (values may be stale)", value=errors)

        if data:
            runs = CounterMetricFamily(
                "jobscraper_search_runs", "Search runs recorded, by source and final status",
                labels=["source", "status"])
            found = CounterMetricFamily(
                "jobscraper_search_jobs_found", "Jobs extracted from search results",
                labels=["source"])
            new = CounterMetricFamily(
                "jobscraper_search_new_jobs", "Jobs seen for the first time by a search",
                labels=["source"])
            limit = CounterMetricFamily(
                "jobscraper_search_page_limit_hits",
                "Runs that stopped at the page limit with a full last page", labels=["source"])
            seconds = CounterMetricFamily(
                "jobscraper_search_run_seconds", "Time spent in finished search runs",
                labels=["source"])
            totals = {}
            for source, status, count, jobs_found, new_jobs, hits, secs in data["runs"]:
                runs.add_metric([source, status], count)
                acc = totals.setdefault(source, [0, 0, 0, 0])
                for i, value in enumerate((jobs_found, new_jobs, hits, secs)):
                    acc[i] += value
            for source, (jobs_found, new_jobs, hits, secs) in sorted(totals.items()):
                found.add_metric([source], jobs_found)
                new.add_metric([source], new_jobs)
                limit.add_metric([source], hits)
                seconds.add_metric([source], secs)
            yield from (runs, found, new, limit, seconds)

            t_runs = CounterMetricFamily(
                "jobscraper_template_runs", "Ok LinkedIn runs per search template",
                labels=["template"])
            t_new = CounterMetricFamily(
                "jobscraper_template_new_jobs", "New jobs per search template",
                labels=["template"])
            t_limit = CounterMetricFamily(
                "jobscraper_template_page_limit_hits", "Page-limit hits per search template",
                labels=["template"])
            for name, count, new_jobs, hits in data["templates"]:
                t_runs.add_metric([name], count)
                t_new.add_metric([name], new_jobs)
                t_limit.add_metric([name], hits)
            yield from (t_runs, t_new, t_limit)

            last_ok = GaugeMetricFamily(
                "jobscraper_last_ok_run_timestamp_seconds",
                "When the newest ok search run finished (unix time)", labels=["source"])
            for source, finished in sorted(data["last_ok"].items()):
                seconds_value = parse_utc_seconds(finished)
                if seconds_value is not None:
                    last_ok.add_metric([source], seconds_value)
            yield last_ok
            yield GaugeMetricFamily("jobscraper_jobs", "Jobs with details and a score",
                                    value=data["jobs"])
            yield GaugeMetricFamily("jobscraper_schema_version", "Applied schema version",
                                    value=data["schema"])
            yield GaugeMetricFamily(
                "jobscraper_skipped_jobs",
                "Jobs taken out of the analysis queue (scripts/skip_jobs.py)",
                value=data["skipped"])
            yield from self._request_metrics(data["requests"])

        if queue:
            pending, oldest = queue
            yield GaugeMetricFamily(
                "jobscraper_analysis_queue_jobs",
                "LinkedIn jobs found by a search and still waiting for their detail fetch",
                value=pending)
            yield GaugeMetricFamily(
                "jobscraper_analysis_queue_oldest_timestamp_seconds",
                "First sighting of the oldest job in the queue (0 when it is empty)",
                value=oldest or 0)

        sizes = GaugeMetricFamily("jobscraper_db_size_bytes",
                                  "Size of the database files", labels=["file"])
        for label, path in (("db", self.db_file), ("wal", Path(str(self.db_file) + "-wal"))):
            try:
                sizes.add_metric([label], path.stat().st_size)
            except OSError:
                sizes.add_metric([label], 0)
        yield sizes

        locks = GaugeMetricFamily("jobscraper_lock_held",
                                  "1 if a live process holds the lock", labels=["lock"])
        for name in ("scraper", "analysis"):
            locks.add_metric([name], lock_held(self.log_dir / f"{name}.lock"))
        yield locks
        yield GaugeMetricFamily(
            "jobscraper_deploy_pending", "1 while a deploy waits to run (scheduled runs skip)",
            value=lock_held(self.log_dir / "deploy.pending"))


def build_registry(db_file, log_dir):
    """Registry with the HTTP metrics, the process metrics and the scraper collector.
    Returns (registry, http_requests, http_duration)."""
    registry = CollectorRegistry()
    requests_total = Counter(
        "jobscraper_http_requests_total", "Web app requests",
        ["method", "route", "status"], registry=registry)
    duration = Histogram(
        "jobscraper_http_request_duration_seconds", "Web app request latency",
        ["route"], registry=registry,
        buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30))
    ProcessCollector(registry=registry)  # Memory / CPU / fds of the web app (Linux only)
    registry.register(ScraperCollector(db_file, log_dir))
    return registry, requests_total, duration
