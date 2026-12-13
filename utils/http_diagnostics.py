"""Counts requests and HTTP 429 answers, and logs what LinkedIn says about them.

Used to find out how the rate limiting works (does it send Retry-After? how often
does a request get a 429?) before changing the pace or the retry wait.
"""
import logging
from collections import Counter

logger = logging.getLogger(__name__)


class RequestStats:
    """Request / 429 counters for one scraper instance (one run)."""

    def __init__(self, name):
        self.name = name
        self.requests = 0
        self.rate_limited = 0
        self.retry_after = Counter()  # Retry-After value ("none" if absent) -> count
        self._dumped_headers = False

    def record(self, response):
        """Count one response; log the details of a 429."""
        self.requests += 1
        if response.status_code != 429:
            return
        self.rate_limited += 1
        retry_after = response.headers.get("Retry-After", "none")
        self.retry_after[retry_after] += 1
        logger.info("%s: 429 (Retry-After: %s, request %d of this run)",
                    self.name, retry_after, self.requests)
        if not self._dumped_headers:
            # Once per run: every header of the first 429, to see what LinkedIn sends
            self._dumped_headers = True
            logger.info("%s: headers of the first 429: %s", self.name,
                        dict(response.headers))

    def summary(self):
        """One line for the end of a run."""
        if not self.requests:
            return "%s: no requests" % self.name
        share = 100.0 * self.rate_limited / self.requests
        return "%s: %d requests, %d rate limited (429, %.0f%%), Retry-After values: %s" % (
            self.name, self.requests, self.rate_limited, share,
            dict(self.retry_after) or "none")
