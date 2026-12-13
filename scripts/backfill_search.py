"""Deep backfill of the LinkedIn searches: every search template over a longer
time window and more result pages than the hourly run, then the keyword analysis
of what is new.

The hourly run looks at the last 2 hours and at most SEARCH_MAX_PAGES (4) pages
per template. This runs the same templates with, by default, the last week, up
to 45 pages and 500 results each, which takes hours (plus one detail request per
new job, with the usual delays: nothing here shortens them). Use it after the
scraper was down, or after adding a template.

It takes the scraper lock (LOG_DIR/scraper.lock, run_scraper.sh's PID format) for
the whole run, so cron runs skip meanwhile, and it never starts while:
  - another scraper run, backfill or migration holds the lock, or
  - a deploy is waiting (LOG_DIR/deploy.pending): the deploy goes first.
By default it waits (checking every --poll seconds, logging when the reason
changes); with --no-wait it exits 1 instead. A deploy that arrives while it
runs waits for it (the deploy never forces; it notifies after 36 h).

Usage:
    python -m scripts.backfill_search --dry-run
    python -m scripts.backfill_search [--since 1w] [--max-pages 45] [--max-results 500]
    nohup python -m scripts.backfill_search > backfill.log 2>&1 &
"""

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import main as pipeline  # noqa: E402
from config.env import LOG_DIR, SEARCH_MAX_DELAY, SEARCH_MIN_DELAY  # noqa: E402
from config.settings import SEARCH_TEMPLATES, TIME_POSTED_MAPPING  # noqa: E402
from scraper import JobScraper  # noqa: E402
from scripts.backfill_apply_type import (  # noqa: E402
    LockHeld, acquire_both, deploy_pending_pid, release_both)
from utils.time_utils import utc_now_iso  # noqa: E402

logger = logging.getLogger(__name__)

LOCK_FILE = LOG_DIR / "scraper.lock"
DEFAULT_SINCE = "1w"
DEFAULT_MAX_PAGES = 45
DEFAULT_MAX_RESULTS = 500
MAX_PAGES_LIMIT = 100  # Same bound as SEARCH_MAX_PAGES


def _max_pages(value):
    try:
        pages = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid --max-pages {value!r}: not a number")
    if not 1 <= pages <= MAX_PAGES_LIMIT:
        raise argparse.ArgumentTypeError(f"--max-pages must be 1-{MAX_PAGES_LIMIT}, got {pages}")
    return pages


def _max_results(value):
    try:
        results = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid --max-results {value!r}: not a number")
    if results < 1:
        raise argparse.ArgumentTypeError(f"--max-results must be at least 1, got {results}")
    return results


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Deep backfill of the LinkedIn searches, then keyword analysis.")
    parser.add_argument("--since", choices=sorted(TIME_POSTED_MAPPING), default=DEFAULT_SINCE,
                        help="time window of every search (default: %(default)s = last week)")
    parser.add_argument("--max-pages", type=_max_pages, default=DEFAULT_MAX_PAGES,
                        help="result pages per search (default: %(default)s; the hourly "
                             "run uses SEARCH_MAX_PAGES)")
    parser.add_argument("--max-results", type=_max_results, default=DEFAULT_MAX_RESULTS,
                        help="results per search (default: %(default)s)")
    parser.add_argument("--no-wait", action="store_true",
                        help="exit 1 instead of waiting for the lock or a pending deploy")
    parser.add_argument("--poll", type=float, default=60,
                        help="seconds between checks while waiting (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what would run; no lock, no requests")
    return parser.parse_args(argv)


def build_templates(since, max_results, templates=None):
    """SEARCH_TEMPLATES with the backfill's time window and result cap."""
    return [dict(t, time_posted=since, max_results=max_results)
            for t in (templates if templates is not None else SEARCH_TEMPLATES)]


def wait_for_lock(lock_path, wait=True, poll=60, sleep=time.sleep):
    """Take the scraper and analysis locks once nobody holds them and no deploy is pending.

    Returns True with the lock taken. With wait=False returns False instead of
    waiting. A deploy that queues between taking the lock and the next look
    gets it: we let go and wait again.
    """
    last_reason = None
    while True:
        reason = None
        pending = deploy_pending_pid(lock_path)
        if pending is not None:
            reason = ("a deploy is pending", pending)
        else:
            try:
                acquire_both(lock_path)  # It searches and analyzes: nothing else may run
            except LockHeld as e:
                reason = ("the scraper or analysis lock is held", e.pid)
            else:
                pending = deploy_pending_pid(lock_path)
                if pending is None:
                    return True
                release_both(lock_path)
                reason = ("a deploy is pending", pending)
        if not wait:
            logger.error("Not starting: %s (PID %s).", *reason)
            return False
        if reason != last_reason:
            logger.info("Waiting: %s (PID %s). Checking every %gs.", *reason, poll)
            last_reason = reason
        sleep(poll)


def _print_plan(args):
    templates = build_templates(args.since, args.max_results)
    requests = len(templates) * args.max_pages
    print(f"Backfill plan: {len(templates)} searches, last {args.since}, up to "
          f"{args.max_pages} pages and {args.max_results} results each")
    print(f"  at most {requests} search requests, {SEARCH_MIN_DELAY:g}-{SEARCH_MAX_DELAY:g} s "
          f"apart (SEARCH_*_DELAY), then one detail request per new job (SCRAPE_*_DELAY)")
    for t in templates:
        print(f"  - {t.get('name', '?')}")


def main(argv=None, lock_path=LOCK_FILE, sleep=time.sleep):
    """Returns the process exit code."""
    args = parse_args(argv)
    if args.dry_run:
        _print_plan(args)
        return 0

    pipeline.setup_logging()
    # A SIGTERM (kill, systemd) must still release the lock
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))

    if not wait_for_lock(lock_path, wait=not args.no_wait, poll=args.poll, sleep=sleep):
        return 1
    try:
        started_at = utc_now_iso()
        logger.info("BACKFILL STARTED: last %s, up to %d pages, %d results per search",
                    args.since, args.max_pages, args.max_results)
        scraper = JobScraper(max_pages=args.max_pages)
        pipeline.multiple_search(build_templates(args.since, args.max_results), scraper=scraper)
        pipeline.analyze_keywords(since=started_at)
        logger.info("BACKFILL FINISHED")
    except Exception:
        logger.exception("Backfill failed")
        return 1
    finally:
        release_both(lock_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
