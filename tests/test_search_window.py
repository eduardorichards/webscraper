"""Catch-up window: the look-back of a search grows after skipped runs, up to a cap."""
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest import mock

from main import multiple_search
from scraper import SearchConfig
from scraper.core.url_builder import LinkedInURLBuilder
from utils.search_window import catchup_window
from utils.sqlite_storage import SQLiteStorage

NOW = datetime(2026, 12, 15, 15, 0, 0, tzinfo=timezone.utc)


def ago(hours):
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestCatchupWindow(unittest.TestCase):
    def test_normal_hourly_cadence_keeps_the_templates_window(self):
        self.assertEqual(catchup_window("2h", ago(1), NOW, 12), ("2h", False))

    def test_a_late_run_widens_a_little_without_flagging_it(self):
        window, extended = catchup_window("2h", ago(1.05), NOW, 12)
        self.assertEqual(window, 7380)
        self.assertFalse(extended)

    def test_two_skipped_runs_look_back_to_the_last_ok_run_plus_the_margin(self):
        self.assertEqual(catchup_window("2h", ago(3), NOW, 12), (4 * 3600, True))

    def test_window_is_capped(self):
        self.assertEqual(catchup_window("2h", ago(40), NOW, 12), (12 * 3600, True))

    def test_off_with_zero(self):
        self.assertEqual(catchup_window("2h", ago(10), NOW, 0), ("2h", False))

    def test_no_history_or_bad_timestamp_keeps_the_window(self):
        self.assertEqual(catchup_window("2h", None, NOW, 12), ("2h", False))
        self.assertEqual(catchup_window("2h", "yesterday", NOW, 12), ("2h", False))

    def test_a_longer_window_than_the_cap_is_never_shortened(self):
        self.assertEqual(catchup_window("1w", ago(30), NOW, 12), ("1w", False))

    def test_unknown_window_is_left_alone(self):
        self.assertEqual(catchup_window("fortnight", ago(5), NOW, 12), ("fortnight", False))


class TestUrl(unittest.TestCase):
    def build(self, time_posted):
        config = SearchConfig(keywords="Java", location="Argentina", time_posted=time_posted)
        with redirect_stdout(StringIO()):
            return LinkedInURLBuilder().build_url(config)

    def test_seconds_go_to_f_tpr(self):
        self.assertIn("f_TPR=r14400", self.build(14400))

    def test_mapping_keys_still_work(self):
        self.assertIn("f_TPR=r7200", self.build("2h"))


class TestMultipleSearch(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.db)
        with redirect_stdout(StringIO()):
            self.storage = SQLiteStorage(db_file=self.db)
        self.scraper = mock.MagicMock(sqlite_storage=self.storage)
        self.scraper.last_jobs_found = self.scraper.last_new_jobs = 0
        self.scraper.last_pages_fetched = 1
        self.scraper.last_hit_page_limit = False

    def run_search(self, **kwargs):
        template = {"name": "Java AR", "keywords": "Java", "location": "Argentina",
                    "time_posted": "2h"}
        with mock.patch("main.time.sleep"), redirect_stdout(StringIO()), \
                self.assertLogs(level="INFO"):
            multiple_search(templates=[template], scraper=self.scraper, **kwargs)
        return self.scraper.search_jobs.call_args[0][0].time_posted

    def seed_ok_run(self, hours_ago):
        run_id = self.storage.start_search_run("Java AR", "Java", "Argentina")
        self.storage.finish_search_run(run_id, 1, 1, "ok")
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE search_runs SET started_at = ? WHERE id = ?",
                     (ago(hours_ago), run_id))
        conn.commit()
        conn.close()

    def test_first_run_uses_the_templates_window(self):
        self.assertEqual(self.run_search(), "2h")

    def test_after_a_gap_the_window_is_wider(self):
        with mock.patch("main.datetime") as fake:
            fake.now.return_value = NOW
            self.seed_ok_run(3)
            self.assertEqual(self.run_search(), 4 * 3600)

    def test_catchup_can_be_turned_off(self):
        self.seed_ok_run(30)
        self.assertEqual(self.run_search(catchup_max_hours=0), "2h")


if __name__ == "__main__":
    unittest.main()
