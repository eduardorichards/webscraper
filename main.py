"""
Main entry point for the Job Scraper application
"""

import argparse
import logging
import time
import random
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from config.env import (ANALYSIS_MAX_MINUTES, LOG_DIR, LOG_LEVEL, SEARCH_CATCHUP_MAX_HOURS,
                        SEARCH_MIN_DELAY, SEARCH_MAX_DELAY, TITLE_FILTER, TITLE_FILTER_MIN_SCORE)
from scraper import JobScraper, SearchConfig
from scraper.models.keyword_config import KeywordConfig
from scraper.core.keyword_matcher import KeywordMatcher
from utils.process_locks import live_pid
from utils.search_window import catchup_window
from utils.sqlite_storage import SQLiteStorage
from utils.title_filter import TitleFilter
from utils.time_utils import utc_now_iso


def setup_logging():
    """Configure logging with rotating file handler."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    log_file = LOG_DIR / "scraper.log"

    handler = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=7
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    )

    logger = logging.getLogger()
    logger.setLevel(LOG_LEVEL)
    logger.addHandler(handler)

    # Also log to stdout
    stdout_handler = logging.StreamHandler()
    stdout_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    )
    logger.addHandler(stdout_handler)

    return logger


def multiple_search(templates=None, scraper=None, catchup_max_hours=None):
    """Run multiple predefined searches, recording one search_runs row each.

    Args:
        templates: Search template dicts (default: SEARCH_TEMPLATES)
        scraper: JobScraper to use (default: a new one on the configured DB)
        catchup_max_hours: cap of the look-back after skipped / failed runs (default:
            SEARCH_CATCHUP_MAX_HOURS; 0 = off). Each template looks back at least its own
            `time_posted`, and further when its last ok run started long ago.
    """
    if catchup_max_hours is None:
        catchup_max_hours = SEARCH_CATCHUP_MAX_HOURS
    if templates is None:
        from config.settings import SEARCH_TEMPLATES
        templates = SEARCH_TEMPLATES

    logger = logging.getLogger()
    if scraper is None:
        scraper = JobScraper()
    storage = scraper.sqlite_storage
    total_jobs_found = 0
    try:
        last_starts = storage.last_ok_run_starts() if catchup_max_hours else {}
    except Exception as e:  # Never let the optional look-back stop the searches
        logger.warning("Catch-up window off, could not read the last runs: %s", e)
        last_starts = {}
    now = datetime.now(timezone.utc)

    logger.info("STARTING BATCH SEARCH")
    print("="*50)

    for i, template in enumerate(templates, 1):
        params = dict(template)  # Don't mutate the shared template
        search_name = params.pop("name", f"Search {i}")
        logger.info(f"Search {i}/{len(templates)}: {search_name}")
        window, extended = catchup_window(
            params.get("time_posted"), last_starts.get(search_name), now, catchup_max_hours)
        if window != params.get("time_posted"):
            params["time_posted"] = window
        if extended:
            logger.warning("Catch-up window of %.1f h for '%s' (last ok run started %s)",
                           window / 3600, search_name, last_starts[search_name])
        print("-" * 40)

        run_id = storage.start_search_run(
            search_name, params.get("keywords"), params.get("location"))
        try:
            search_config = SearchConfig(**params)
            scraper.search_jobs(
                search_config, save_results=True,
                search_run_id=run_id, raise_errors=True)
        except Exception as e:
            logger.error(f"Search '{search_name}' failed: {e}")
            # Pages saved before the failure stay in job_searches
            storage.finish_search_run(
                run_id, jobs_found=scraper.last_jobs_found,
                new_jobs=scraper.last_new_jobs,
                status='error', error=str(e) or type(e).__name__,
                pages_fetched=scraper.last_pages_fetched,
                hit_page_limit=scraper.last_hit_page_limit)
        else:
            total_jobs_found += scraper.last_jobs_found
            storage.finish_search_run(
                run_id, jobs_found=scraper.last_jobs_found,
                new_jobs=scraper.last_new_jobs, status='ok',
                pages_fetched=scraper.last_pages_fetched,
                hit_page_limit=scraper.last_hit_page_limit)
            logger.info(
                f"Found {scraper.last_jobs_found} jobs ({scraper.last_new_jobs} new) "
                f"in {scraper.last_pages_fetched} page(s) in search '{search_name}'")
        scraper.stats.flush(storage)

        # Random delay between searches to avoid rate limiting
        if i < len(templates):
            delay = random.uniform(SEARCH_MIN_DELAY, SEARCH_MAX_DELAY)
            logger.info(f"Waiting {delay:.1f}s before next search...")
            time.sleep(delay)

    # Show final statistics
    logger.info(f"BATCH SEARCH COMPLETE - Total jobs found: {total_jobs_found}")
    logger.info(scraper.stats.summary())

    # Show DB statistics
    stats = scraper.sqlite_storage.get_stats()
    if stats:
        logger.info(
            f"DB stats - Total: {stats['total_jobs']}, "
            f"Companies: {stats['unique_companies']}, "
            f"Locations: {stats['unique_locations']}"
        )


def analyze_keywords(keywords=None, weights=None, top_n=20, since=None,
                     max_minutes=None, should_stop=None):
    """
    Analyze stored jobs for keyword matches.

    Jobs from aggregator companies are not fetched (see KeywordMatcher).

    Args:
        keywords: List of keywords to search for (uses defaults if None)
        weights: Optional dict of keyword weights
        top_n: Number of top results to display
        since: UTC ISO timestamp; the skipped aggregator fetches logged are
            those first seen at or after it (default: all pending ones)
        max_minutes: time budget of the pass (default: no limit), see
            KeywordMatcher.analyze_jobs()
        should_stop: callable checked before every job, see
            KeywordMatcher.analyze_jobs()
    """
    from config.keyword_settings import DEFAULT_KEYWORDS, WEIGHTED_KEYWORDS

    logger = logging.getLogger()

    # Use provided keywords or defaults
    if keywords is None:
        keywords = DEFAULT_KEYWORDS
    if weights is None:
        weights = WEIGHTED_KEYWORDS

    logger.info("KEYWORD ANALYSIS")
    print("=" * 50)

    # Create keyword config
    keyword_config = KeywordConfig(
        keywords=keywords,
        weights=weights
    )

    # Initialize storage and matcher
    storage = SQLiteStorage()
    title_filter = TitleFilter.load(min_score=TITLE_FILTER_MIN_SCORE) if TITLE_FILTER else None
    matcher = KeywordMatcher(storage, keyword_config, title_filter=title_filter)

    # Run analysis
    results = matcher.analyze_jobs(since=since, max_minutes=max_minutes,
                                   should_stop=should_stop)

    # Each analyzed job refreshed its own row of the job list table; this
    # rebuild also picks up what changed without one (e.g. new search hits)
    storage.refresh_job_summary()

    # Display results
    if results:
        matcher.display_results(results, top_n=top_n)

        # Show statistics
        stats = storage.get_analysis_stats()
        logger.info(
            f"Analysis stats - Analyzed: {stats['total_analyzed']}, "
            f"Avg score: {stats['avg_score']:.1f}, "
            f"Max score: {stats['max_score']:.1f}"
        )
    else:
        logger.info("No jobs to analyze. Run multiple_search() first to collect jobs.")

    return results


def collect_ats_jobs():
    """Read the ATS boards of the active companies in config/companies.json,
    storing and scoring kept postings (see scraper/sources/ats_collector.py)."""
    from config.keyword_settings import DEFAULT_KEYWORDS, WEIGHTED_KEYWORDS
    from scraper.sources.ats_collector import collect_ats

    keyword_config = KeywordConfig(keywords=DEFAULT_KEYWORDS, weights=WEIGHTED_KEYWORDS)
    storage = SQLiteStorage()
    results = collect_ats(storage, keyword_config)
    storage.refresh_job_summary()  # See analyze_keywords()
    return results


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Collect and score job postings.")
    parser.add_argument(
        "--source", choices=("linkedin", "ats"), default="linkedin",
        help="linkedin (default): LinkedIn searches + keyword analysis; "
             "ats: only the Greenhouse/Lever/Ashby boards in config/companies.json")
    parser.add_argument(
        "--phase", choices=("all", "search", "analyze"), default="all",
        help="with --source linkedin: all (default) = searches then analysis in one run; "
             "search = only the searches; analyze = only the detail fetches and scoring "
             "of jobs found earlier, within ANALYSIS_MAX_MINUTES")
    args = parser.parse_args(argv)
    if args.source == "ats" and args.phase != "all":
        parser.error("--phase only applies to --source linkedin")
    return args


def deploy_pending_reason():
    """Why an analysis pass should stop now: a deploy is waiting for the locks.
    deploy.sh writes deploy.pending (`<pid> <time>`) next to the lock files."""
    pid = live_pid(LOG_DIR / "deploy.pending")
    return f"deploy pending (PID {pid})" if pid else None


def run(args):
    """Do what the command line asked for (see parse_args)."""
    if args.source == "ats":
        collect_ats_jobs()
        return

    run_started_at = utc_now_iso()

    if args.phase in ("all", "search"):
        # Run batch job search
        multiple_search()

    if args.phase == "analyze":
        # Detail fetches are slow (429 waits): a time budget keeps a pass short,
        # the next one continues. A deploy waits for this pass (and the searches skip
        # while it is pending), so the pass yields to it instead of using its budget.
        analyze_keywords(max_minutes=ANALYSIS_MAX_MINUTES or None,
                         should_stop=deploy_pending_reason)
    elif args.phase == "all":
        # Analyze existing jobs for keywords
        analyze_keywords(since=run_started_at)


if __name__ == "__main__":
    args = parse_args()
    setup_logging()
    logger = logging.getLogger()

    try:
        run(args)
    except Exception:
        logger.exception("Scraper failed with an error")
        raise
