"""Tests for the request / 429 counters."""
import unittest
from unittest.mock import Mock

from utils.http_diagnostics import RequestStats


class TestRequestStats(unittest.TestCase):

    def setUp(self):
        self.stats = RequestStats("test_scraper")

    def test_200_response(self):
        self.stats.record(Mock(status_code=200))
        self.assertEqual(self.stats.requests, 1)
        self.assertEqual(self.stats.rate_limited, 0)

    def test_429_with_retry_after(self):
        self.stats.record(Mock(status_code=429, headers={"Retry-After": "5"}))
        self.assertEqual(self.stats.requests, 1)
        self.assertEqual(self.stats.rate_limited, 1)
        self.assertEqual(self.stats.retry_after["5"], 1)

    def test_429_without_retry_after(self):
        self.stats.record(Mock(status_code=429, headers={}))
        self.assertEqual(self.stats.rate_limited, 1)
        self.assertEqual(self.stats.retry_after["none"], 1)

    def test_headers_logged_once(self):
        response = Mock(status_code=429, headers={"Retry-After": "5"})
        with self.assertLogs("utils.http_diagnostics", level="INFO") as cm:
            self.stats.record(response)
            self.stats.record(response)
        dumps = [line for line in cm.output if "headers of the first 429" in line]
        self.assertEqual(len(dumps), 1)

    def test_summary_no_requests(self):
        self.assertEqual(self.stats.summary(), "test_scraper: no requests")

    def test_summary_with_requests(self):
        ok = Mock(status_code=200)
        limited = Mock(status_code=429, headers={"Retry-After": "5"})
        for response in (ok, ok, limited, ok):
            self.stats.record(response)
        summary = self.stats.summary()
        self.assertIn("4 requests", summary)
        self.assertIn("1 rate limited", summary)
        self.assertIn("25%", summary)


if __name__ == "__main__":
    unittest.main()
