"""Time what the job list page asks the database for (read-only).

Runs the storage calls of `GET /` with the web UI's default filters, a few
times each, and then the whole page through Flask's test client, for three
time windows. Use it to see where the time goes, on the server or on a copy of
the database, and to compare before / after a change.

It only reads: SQLiteStorage() does not write to a database that is migrated
(it refuses one that is behind), and the page only runs SELECTs.

Usage:
    python -m scripts.profile_web [--db PATH] [--runs 5] [--days 7 30 all]
"""

import argparse
import contextlib
import io
import os
import statistics
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_DAYS = ("7", "30", "all")


def _timed(runs, fn, *args, **kwargs):
    """(result, min ms, median ms) of calling fn `runs` times."""
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        result = fn(*args, **kwargs)
        samples.append((time.perf_counter() - started) * 1000)
    return result, min(samples), statistics.median(samples)


def profile(runs, days_options, out=print):
    """Print the timings; returns {days: full page median ms}."""
    import web_app
    from utils.sqlite_storage import SQLiteStorage

    with contextlib.redirect_stdout(io.StringIO()):
        storage = SQLiteStorage()
    client = web_app.app.test_client()
    pages = {}
    for days in days_options:
        value = None if days == "all" else int(days)
        filters = dict(
            min_score=0.0, max_score=None, min_match=None, days=value, location=None, hours=None,
            search=None, employment_types=[], keywords=[], under_25=False, applied="hide",
            hide_blacklisted=True, apply_type=None, source=None, hide_aggregators=True,
            hide_above_level=True)
        out(f"\n=== last {days} days" if days != "all" else "\n=== all time")
        total, mn, med = _timed(runs, storage.count_job_summary, unique=True, **filters)
        rows = [(f"count_job_summary (= {total})", mn, med)]
        jobs, mn, med = _timed(
            runs, storage.get_job_summary, unique=True, page=1, per_page=50,
            sort=storage.DEFAULT_SORT, direction=storage.DEFAULT_DIRECTION, **filters)
        rows.append((f"get_job_summary, page 1 ({len(jobs)} rows)", mn, med))
        ids = [job["linkedin_job_id"] for job in jobs]
        for label, fn, args in (
                ("get_description_snippets", storage.get_description_snippets, (ids,)),
                ("get_application_status", storage.get_application_status, (jobs,)),
                ("get_analysis_stats", storage.get_analysis_stats, ()),
                ("get_blacklisted_companies", storage.get_blacklisted_companies, ()),
                ("get_employment_types", storage.get_employment_types, ())):
            _, mn, med = _timed(runs, fn, *args)
            rows.append((label, mn, med))
        for label, mn, med in rows:
            out(f"  {label:44} min {mn:8.1f} ms   median {med:8.1f} ms")
        url = "/" if days == "7" else f"/?days={days}"
        client.get(url)  # Warm-up
        response, mn, med = _timed(runs, client.get, url)
        assert response.status_code == 200, response.status_code
        calls = sum(row[2] for row in rows)
        out(f"  {'FULL PAGE ' + url:44} min {mn:8.1f} ms   median {med:8.1f} ms"
            f"   (storage calls {calls:.0f} ms, the rest {max(0.0, med - calls):.0f} ms)")
        pages[days] = med
    return pages


def main(argv=None):
    parser = argparse.ArgumentParser(description="Time the job list page's queries (read-only).")
    parser.add_argument("--db", type=Path, help="database file (default: DB_PATH / data/database)")
    parser.add_argument("--runs", type=int, default=5, help="repetitions per call (default 5)")
    parser.add_argument("--days", nargs="+", default=list(DEFAULT_DAYS),
                        choices=("1", "7", "14", "30", "all"),
                        help="time windows of the list (default: 7 30 all)")
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.db:  # Before config.env is imported
        os.environ["DB_PATH"] = str(args.db.resolve())
    profile(args.runs, args.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
