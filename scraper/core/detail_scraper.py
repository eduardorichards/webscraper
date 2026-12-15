"""Scraper for LinkedIn job detail pages with anti-detection measures."""
import requests
from bs4 import BeautifulSoup
import time
import random
import re
from urllib.parse import urlparse

from config.keyword_settings import USER_AGENTS
from utils.http_diagnostics import RequestStats
from config.env import (
    SCRAPE_MIN_DELAY,
    SCRAPE_MAX_DELAY,
    BATCH_SIZE,
    BATCH_PAUSE,
    RETRY_DELAY,
    MAX_RETRIES,
)


# Logged-out LinkedIn shows bounds instead of exact counts for very low and
# very high numbers. Spanish variants cover pages served in es-* locales.
_UNDER_MARKERS = ('first', 'primer')
_OVER_MARKERS = ('over', 'más de', 'mas de')


def parse_applicant_text(text):
    """Parse LinkedIn's applicant caption into (count, qualifier).

      "Be among the first 25 applicants" → (25, 'under')   fewer than 25
      "Over 200 applicants"              → (200, 'over')   more than 200
      "101 applicants" / "1,234 ..."     → (101, None)     exact

    Returns (None, None) if the text has no number.
    """
    if not text:
        return None, None
    text = text.lower()
    match = re.search(r'\d[\d,.]*', text)
    if not match:
        return None, None
    count = int(re.sub(r'[,.]', '', match.group(0)))

    if any(marker in text for marker in _UNDER_MARKERS):
        return count, 'under'
    if any(marker in text for marker in _OVER_MARKERS):
        return count, 'over'
    return count, None


# Logged-out job pages carry no visible "Easy Apply" label: both types show an
# "Apply" button. The type is only exposed through LinkedIn's tracking names on
# the apply controls (checked against logged-in pages on 2026-11-14):
#   Easy Apply → "public_jobs_apply-link-onsite" on the Apply button
#   External   → "public_jobs_apply-link-offsite_..." in the sign-in modal
# The external target URL is not exposed to logged-out visitors.
_EASY_APPLY_MARKER = 'public_jobs_apply-link-onsite'
_EXTERNAL_MARKER = 'public_jobs_apply-link-offsite'
# Visible notice on a closed job page that LinkedIn still serves (not verified
# against a live page, so it can only turn a result into "unknown").
_CLOSED_MARKERS = ('no longer accepting applications', 'ya no se aceptan solicitudes')


def is_closed_job_url(final_url):
    """True if a job page request ended away from the job itself.

    LinkedIn redirects expired jobs to a search page, e.g.
    es.linkedin.com/jobs/administrador-de-sistemas-empleos?trk=expired_jd_redirect
    """
    if not final_url:
        return False
    return ('expired_jd_redirect' in final_url
            or '/jobs/view/' not in urlparse(final_url).path)


def parse_apply_type(soup):
    """Detect the application type of a logged-out job page.

    Returns 'easy_apply', 'external', or None when unknown (no markers, both
    markers, or the page says the job is closed).
    """
    names = [el.get('data-tracking-control-name', '')
             for el in soup.select('[data-tracking-control-name*="apply-link-"]')]
    easy_apply = any(n == _EASY_APPLY_MARKER or n.startswith(_EASY_APPLY_MARKER + '_')
                     for n in names)
    external = any(n.startswith(_EXTERNAL_MARKER) for n in names)
    if easy_apply == external or _shows_closed_notice(soup):
        return None
    return 'easy_apply' if easy_apply else 'external'


def _shows_closed_notice(soup):
    """True if page text outside the job description says it's closed."""
    for text in soup.find_all(string=True):
        lowered = text.lower()
        if (any(marker in lowered for marker in _CLOSED_MARKERS)
                and not text.find_parent(class_='show-more-less-html__markup')):
            return True
    return False


class DetailScraper:
    """Scrapes job detail pages using requests with anti-detection measures."""

    def __init__(self, min_delay=None, max_delay=None, batch_size=None, batch_pause=None):
        """
        Initialize the detail scraper.

        Args:
            min_delay: Minimum delay between requests (default from config)
            max_delay: Maximum delay between requests (default from config)
            batch_size: Number of jobs per batch before pause (default from config)
            batch_pause: Seconds to pause between batches (default from config)
        """
        self.min_delay = min_delay or SCRAPE_MIN_DELAY
        self.max_delay = max_delay or SCRAPE_MAX_DELAY
        self.batch_size = batch_size or BATCH_SIZE
        self.batch_pause = batch_pause or BATCH_PAUSE
        self.request_count = 0
        # One connection with its cookies and one User-Agent for the whole run, like a
        # single browser: a new connection and a different User-Agent on every request
        # from the same IP is not what a person does
        self.user_agent = random.choice(USER_AGENTS)
        self.session = requests.Session()
        self.session.headers.update(self._get_headers())
        self.stats = RequestStats('Detail requests', kind='detail')

    def _get_headers(self):
        """Get request headers (the User-Agent is chosen once per scraper)."""
        return {
            'User-Agent': self.user_agent,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-User': '?1',
        }

    def scrape_job_details(self, job_url, retry_count=0):
        """
        Scrape full details from a LinkedIn job page.

        Args:
            job_url: URL of the job posting
            retry_count: Current retry attempt (internal use)

        Returns:
            dict with job details, {'closed': True} if the job is no longer
            available, or None if the fetch failed
        """
        try:
            response = self.session.get(job_url, timeout=15)
            self.stats.record(response)

            # Handle rate limiting
            if response.status_code == 429:
                if retry_count < MAX_RETRIES:
                    print(f"  ⚠️ Rate limited. Waiting {RETRY_DELAY}s before retry {retry_count + 1}/{MAX_RETRIES}...")
                    time.sleep(RETRY_DELAY)
                    self.stats.waited(RETRY_DELAY)
                    return self.scrape_job_details(job_url, retry_count + 1)
                else:
                    print(f"  ❌ Max retries reached for {job_url}")
                    self.stats.fetched('gave_up')
                    return None

            response.raise_for_status()

            # Expired jobs redirect to a search page: nothing to extract
            if is_closed_job_url(response.url):
                print(f"  ⚠️ Job closed (redirected to {response.url})")
                self.stats.fetched('closed')
                self._apply_rate_limiting()
                return {'closed': True}

            soup = BeautifulSoup(response.content, 'html.parser')

            # Extract all data
            applicant_count, applicant_count_qualifier = self._extract_applicant_count(soup)
            result = {
                'description': self._extract_description(soup),
                'applicant_count': applicant_count,
                'applicant_count_qualifier': applicant_count_qualifier,
                'apply_type': parse_apply_type(soup),
                # Not exposed on logged-out pages; kept for when it can be extracted
                'apply_url': None,
                **self._extract_job_criteria(soup)
            }
            self.stats.fetched('ok')

            # Rate limiting with batch pauses
            self._apply_rate_limiting()

            return result

        except requests.exceptions.RequestException as e:
            print(f"  ❌ Error scraping {job_url}: {e}")
            self.stats.fetched('error')
            return None

    def _apply_rate_limiting(self):
        """Apply rate limiting between requests."""
        self.request_count += 1

        if self.request_count % self.batch_size == 0:
            print(f"\n  ⏸️ Batch complete ({self.request_count} jobs). Pausing {self.batch_pause}s...")
            time.sleep(self.batch_pause)
        else:
            delay = random.uniform(self.min_delay, self.max_delay)
            time.sleep(delay)

    def _extract_description(self, soup):
        """Extract job description text."""
        elem = soup.select_one('div.show-more-less-html__markup')
        if elem:
            # Get text with spaces between elements
            return elem.get_text(separator=' ', strip=True)
        return None

    def _extract_applicant_count(self, soup):
        """Extract the applicant count and its qualifier.

        Returns:
            tuple (count, qualifier) as described in parse_applicant_text();
            (None, None) if the element is missing.
        """
        # Element can be <span> or <figcaption> with same class
        elem = soup.select_one('.num-applicants__caption')
        if not elem:
            return None, None
        return parse_applicant_text(elem.get_text(strip=True))

    def _extract_job_criteria(self, soup):
        """Extract seniority level, employment type, etc."""
        criteria = {
            'seniority_level': None,
            'employment_type': None,
            'job_function': None,
            'industries': None,
        }

        items = soup.select('li.description__job-criteria-item')
        for item in items:
            header = item.select_one('h3.description__job-criteria-subheader')
            value = item.select_one('span.description__job-criteria-text')

            if header and value:
                header_text = header.get_text(strip=True).lower()
                value_text = value.get_text(strip=True)

                if 'seniority' in header_text:
                    criteria['seniority_level'] = value_text
                elif 'employment' in header_text:
                    criteria['employment_type'] = value_text
                elif 'function' in header_text:
                    criteria['job_function'] = value_text
                elif 'industr' in header_text:
                    criteria['industries'] = value_text

        return criteria

    def scrape_batch(self, jobs, progress_callback=None):
        """
        Scrape details for multiple jobs.

        Args:
            jobs: List of job dicts with 'id' and 'job_url' keys
            progress_callback: Optional callback(current, total, job) for progress updates

        Returns:
            dict: {job_id: details_dict or None}
        """
        results = {}
        total = len(jobs)

        print(f"\n🔍 Starting to scrape {total} job detail pages...")
        print(f"   Estimated time: {total * (self.min_delay + self.max_delay) / 2 / 60:.1f} minutes")

        for i, job in enumerate(jobs):
            job_id = job['id']
            job_url = job['job_url']

            if progress_callback:
                progress_callback(i + 1, total, job)
            else:
                print(f"  [{i + 1}/{total}] Scraping: {job.get('title', 'Unknown')[:40]}...")

            details = self.scrape_job_details(job_url)
            results[job_id] = details

        print(f"\n✅ Completed scraping {total} jobs")
        return results
