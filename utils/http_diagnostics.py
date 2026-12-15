"""Counts requests and HTTP 429 answers, and logs what LinkedIn says about them.

Used to find out how the rate limiting works (does it send Retry-After? how often
does a request get a 429?) before changing the pace or the retry wait.

The counts also go to the `request_stats` table (hourly buckets, see
`SQLiteStorage.add_request_stats()`), so /metrics can show them: call `flush(storage)`
after each job / search template. A failed write only logs a warning and keeps the
counts for the next flush; it never stops a run.
"""
import logging
from collections import Counter

logger = logging.getLogger(__name__)

# How a fetch (one page, including its 429 retries) ended
FETCH_RESULTS = ("ok", "closed", "gave_up", "error")
# Columns of request_stats besides hour / kind
STAT_FIELDS = ("requests", "rate_limited", "retry_wait_seconds") + FETCH_RESULTS


class RequestStats:
    """Request / 429 counters for one scraper instance (one run).

    kind: 'search' or 'detail', the request_stats bucket the counts go to; None keeps
    them only for the log summary."""

    def __init__(self, name, kind=None):
        self.name = name
        self.kind = kind
        self.requests = 0
        self.rate_limited = 0
        self.retry_after = Counter()  # Retry-After value ("none" if absent) -> count
        self._dumped_headers = False
        self.pending = Counter()  # Not yet written to request_stats

    def record(self, response):
        """Count one response; log the details of a 429."""
        self.requests += 1
        self.pending["requests"] += 1
        if response.status_code != 429:
            return
        self.rate_limited += 1
        self.pending["rate_limited"] += 1
        retry_after = response.headers.get("Retry-After", "none")
        self.retry_after[retry_after] += 1
        logger.info("%s: 429 (Retry-After: %s, request %d of this run)",
                    self.name, retry_after, self.requests)
        if not self._dumped_headers:
            # Once per run: every header of the first 429, to see what LinkedIn sends
            self._dumped_headers = True
            logger.info("%s: headers of the first 429: %s", self.name,
                        dict(response.headers))

    def waited(self, seconds):
        """Count time slept before retrying a 429."""
        self.pending["retry_wait_seconds"] += seconds

    def fetched(self, result):
        """Count how a fetch ended: one of FETCH_RESULTS."""
        if result not in FETCH_RESULTS:
            raise ValueError("unknown fetch result: %r" % (result,))
        self.pending[result] += 1

    def flush(self, storage):
        """Add the pending counts to request_stats (current UTC hour). Never raises."""
        if not self.kind or not +self.pending:
            return
        counts = dict(self.pending)
        try:
            storage.add_request_stats(self.kind, counts)
        except Exception as e:  # Locked, old schema... keep them for the next flush
            logger.warning("%s: could not save request stats: %s", self.name, e)
            return
        self.pending = Counter()

    def summary(self):
        """One line for the end of a run."""
        if not self.requests:
            return "%s: no requests" % self.name
        share = 100.0 * self.rate_limited / self.requests
        return "%s: %d requests, %d rate limited (429, %.0f%%), Retry-After values: %s" % (
            self.name, self.requests, self.rate_limited, share,
            dict(self.retry_after) or "none")
