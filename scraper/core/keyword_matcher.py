"""Orchestrator for keyword matching workflow."""
import logging
import time

from utils.job_keys import job_url_for
from utils.time_utils import utc_now_iso

from ..models.match_result import MatchResult
from ..analyzers.keyword_analyzer import KeywordAnalyzer
from .detail_scraper import DetailScraper

logger = logging.getLogger(__name__)


class KeywordMatcher:
    """Orchestrates the keyword matching workflow."""

    def __init__(self, sqlite_storage, keyword_config, title_filter=None):
        self.storage = sqlite_storage
        self.keyword_config = keyword_config
        self.title_filter = title_filter  # utils.title_filter.TitleFilter, or None (off)
        self.detail_scraper = DetailScraper()
        self.analyzer = KeywordAnalyzer(keyword_config)

    def analyze_jobs(self, since=None, max_minutes=None, should_stop=None):
        """
        Analyze jobs for keyword matches.

        Only jobs without a job_posts row are analyzed. Jobs from aggregator
        companies are not fetched: their search hits stay in job_searches
        without a job_posts row. The number skipped is logged.

        Args:
            since: UTC ISO timestamp; count skipped aggregator jobs first seen
                at or after it (default: all pending ones)
            max_minutes: stop before the next job once this many minutes have
                passed (default: no limit); the rest is picked up by the next run
            should_stop: callable checked before every job; a non-empty string
                (the reason) stops the pass like the time budget does

        Returns:
            list[MatchResult]: Results sorted by weighted_score descending
        """
        jobs = self.storage.get_jobs_without_analysis(exclude_aggregators=True)
        jobs = self._apply_title_filter(jobs)
        skipped = self.storage.count_skipped_aggregator_jobs(since=since)
        logger.info(
            "Skipped %d detail fetches for aggregator companies%s",
            skipped, "" if since is None else " (new in this run)")

        if not jobs:
            print("No jobs to analyze.")
            return []

        print(f"\n📊 Analyzing {len(jobs)} jobs for {len(self.keyword_config.keywords)} keywords...")
        print(f"   Keywords: {', '.join(self.keyword_config.keywords[:5])}{'...' if len(self.keyword_config.keywords) > 5 else ''}")

        results = []
        deadline = time.monotonic() + max_minutes * 60 if max_minutes else None

        for i, job in enumerate(jobs):
            if deadline is not None and time.monotonic() >= deadline:
                logger.info(
                    "Analysis time budget (%s min) reached: %d of %d jobs done, "
                    "the rest waits for the next pass",
                    max_minutes, i, len(jobs))
                break
            reason = should_stop() if should_stop else None
            if reason:
                logger.info(
                    "Analysis stopped (%s): %d of %d jobs done, "
                    "the rest waits for the next pass", reason, i, len(jobs))
                break
            linkedin_job_id = job['linkedin_job_id']
            # get_jobs_without_analysis() only returns LinkedIn IDs
            job_url = job_url_for(linkedin_job_id)

            print(f"\n  [{i + 1}/{len(jobs)}] {job.get('title', 'Unknown')[:50]}...")

            result = MatchResult(linkedin_job_id=linkedin_job_id)
            result.date_time = utc_now_iso()

            # Scrape job details
            details = self.detail_scraper.scrape_job_details(job_url)

            if details and details.get('closed'):
                # Saved like a failed fetch: no description, scraped_at NULL
                result.keyword_matches = {kw: 0 for kw in self.keyword_config.keywords}
                print(f"      ✗ Job closed")
            elif details:
                result.scraped_at = utc_now_iso()
                result.description = details.get('description')
                result.applicant_count = details.get('applicant_count')
                result.applicant_count_qualifier = details.get('applicant_count_qualifier')
                result.employment_type = details.get('employment_type')
                result.job_function = details.get('job_function')
                result.seniority_level = details.get('seniority_level')
                result.industries = details.get('industries')
                result.apply_type = details.get('apply_type')
                result.apply_url = details.get('apply_url')

                # Analyze for keywords
                result.keyword_matches = self.analyzer.analyze(result.description)
                result.calculate_score(self.keyword_config)

                print(f"      ✓ Score: {result.weighted_score:.1f} | Match: {result.match_percentage:.0f}% | Applicants: {result.applicant_count or 'N/A'}")
            else:
                result.keyword_matches = {kw: 0 for kw in self.keyword_config.keywords}
                print(f"      ✗ Failed to scrape")

            # Save to database immediately (for resume capability)
            self.storage.save_job_analysis(result)
            self.detail_scraper.stats.flush(self.storage)
            results.append(result)

        # Sort by score descending
        results.sort(key=lambda r: r.weighted_score, reverse=True)

        print(f"\n✅ Analysis complete! {len(results)} jobs analyzed.")
        logger.info(self.detail_scraper.stats.summary())

        return results

    def _apply_title_filter(self, jobs):
        """Drop the queued jobs whose title says they are out of scope (recorded in
        skipped_jobs, so they are not looked at again) and put the likely ones first."""
        if not self.title_filter or not jobs:
            return jobs
        kept, skipped = self.title_filter.split_queue(jobs)
        if skipped:
            self.storage.skip_jobs(skipped, "title filter")
        logger.info("Title filter: skipped %d of %d queued jobs, %d left to analyze",
                    len(skipped), len(jobs), len(kept))
        return kept

    def get_ranked_jobs(self, min_score=0, min_keywords=0, limit=None):
        """Get previously analyzed jobs, ranked by score."""
        return self.storage.get_analyzed_jobs(
            min_score=min_score,
            min_keywords=min_keywords,
            limit=limit
        )

    def display_results(self, results, top_n=10):
        """Display analysis results in a formatted way."""
        print(f"\n{'=' * 70}")
        print(f"TOP {min(top_n, len(results))} JOBS BY KEYWORD MATCH SCORE")
        print('=' * 70)

        for i, result in enumerate(results[:top_n], 1):
            if isinstance(result, MatchResult):
                score = result.weighted_score
                match_pct = result.match_percentage
                applicants = result.applicant_count
                matched_kws = result.matched_keywords
                url = result.job_url
                linkedin_id = result.linkedin_job_id
            else:
                score = result.get('weighted_score', 0)
                match_pct = result.get('match_percentage', 0)
                applicants = result.get('applicant_count')
                matched_kws = result.get('matched_keywords', [])
                linkedin_id = result.get('linkedin_job_id', '')
                url = job_url_for(linkedin_id, result.get('job_url'))

            title = result.get('title', 'Unknown') if isinstance(result, dict) else linkedin_id
            company = result.get('company', 'Unknown') if isinstance(result, dict) else ''

            print(f"\n{i}. {title}")
            print(f"   Company: {company}")
            print(f"   Score: {score:.1f} | Match: {match_pct:.0f}% | Applicants: {applicants or 'N/A'}")
            print(f"   Keywords: {', '.join(matched_kws) if matched_kws else 'None'}")
            print(f"   URL: {url}")

        print(f"\n{'=' * 70}")
