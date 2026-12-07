"""How much of each search the hourly run leaves out because of the page limit.

Every search run records the pages it fetched and whether it stopped at
SEARCH_MAX_PAGES with the last page still full (`hit_page_limit = 1`: there
was more and it was not fetched). This reads that history (read-only) and
shows, per search, how often that happens.

It is a lower bound of what is left out: a run that hit the limit missed at
least one more page (10 jobs), but not how many more exist. If a search hits
the limit often, raise SEARCH_MAX_PAGES in .env (each extra page is one more
request per search and run, plus one detail request per new job).

Usage:
    python -m scripts.search_coverage [--days 7] [--db PATH]
"""

import argparse
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.env import DB_PATH, SEARCH_MAX_PAGES  # noqa: E402
from config.settings import SEARCH_MORE_PAGE_SIZE  # noqa: E402

FLAG_PCT = 25  # Searches at the limit in at least this share of runs are flagged

QUERY = """
SELECT template_name,
       COUNT(*) AS runs,
       COALESCE(SUM(hit_page_limit), 0) AS at_limit,
       AVG(jobs_found) AS avg_found,
       MAX(jobs_found) AS max_found,
       AVG(new_jobs) AS avg_new,
       AVG(pages_fetched) AS avg_pages
FROM search_runs
WHERE pages_fetched IS NOT NULL
  AND status = 'ok'
  AND started_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)
GROUP BY template_name
ORDER BY 1.0 * COALESCE(SUM(hit_page_limit), 0) / COUNT(*) DESC, AVG(jobs_found) DESC
"""


def _days(value):
    try:
        days = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid --days {value!r}: not a number")
    if days < 1:
        raise argparse.ArgumentTypeError(f"--days must be at least 1, got {days}")
    return days


def fetch_rows(db_file, days):
    """One row per search: (name, runs, at_limit, avg_found, max_found, avg_new, avg_pages)."""
    uri = Path(db_file).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        return conn.execute(QUERY, (f"-{days} days",)).fetchall()
    finally:
        conn.close()


def format_report(rows, days, max_pages=SEARCH_MAX_PAGES):
    if not rows:
        return (f"No search runs with page data in the last {days} days "
                f"(runs before pagination have none).")
    lines = [f"Searches in the last {days} days, SEARCH_MAX_PAGES={max_pages}",
             f"{'search':26} {'runs':>5} {'at limit':>9} {'%':>5} {'avg found':>10} "
             f"{'max':>4} {'avg new':>8} {'avg pages':>10}"]
    total_runs = total_hits = 0
    for name, runs, hits, avg_found, max_found, avg_new, avg_pages in rows:
        pct = 100.0 * hits / runs
        flag = " *" if pct >= FLAG_PCT else ""
        lines.append(f"{name or '?':26} {runs:>5} {hits:>9} {pct:>4.0f}% {avg_found:>10.1f} "
                     f"{max_found:>4} {(avg_new or 0):>8.1f} {avg_pages:>10.1f}{flag}")
        total_runs += runs
        total_hits += hits
    lines.append("")
    lines.append(f"{total_hits} of {total_runs} runs ({100.0 * total_hits / total_runs:.0f}%) "
                 f"stopped at the page limit with more results available.")
    lines.append(f"That left at least {total_hits * SEARCH_MORE_PAGE_SIZE} jobs unfetched "
                 f"(one more page of {SEARCH_MORE_PAGE_SIZE} per such run; the real number is higher).")
    flagged = [r[0] for r in rows if 100.0 * r[2] / r[1] >= FLAG_PCT]
    if flagged:
        lines.append(f"* at the limit in {FLAG_PCT}% or more of their runs: {', '.join(flagged)}.")
        lines.append("Consider a higher SEARCH_MAX_PAGES in .env (no restart needed: every "
                     "scraper run reads it).")
    else:
        lines.append(f"No search is at the limit in {FLAG_PCT}% or more of its runs: "
                     f"{max_pages} pages are enough for them.")
    return "\n".join(lines)


def main(argv=None, db_file=None):
    parser = argparse.ArgumentParser(description="Report how often searches hit the page limit.")
    parser.add_argument("--days", type=_days, default=7, help="look back this many days (default 7)")
    parser.add_argument("--db", type=Path, default=db_file or DB_PATH, help="database file")
    args = parser.parse_args(argv)
    try:
        rows = fetch_rows(args.db, args.days)
    except sqlite3.Error as e:
        print(f"Cannot read {args.db}: {e}", file=sys.stderr)
        return 1
    print(format_report(rows, args.days))
    return 0


if __name__ == "__main__":
    sys.exit(main())
