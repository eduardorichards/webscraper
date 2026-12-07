"""Tests for scripts/profile_web.py (temp database)."""

import os
import tempfile
import unittest
from unittest import mock

from scripts import profile_web
from utils.sqlite_storage import SQLiteStorage


class ProfileWebTest(unittest.TestCase):

    def test_times_every_call_and_the_page_without_writing(self):
        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, db_path)
        SQLiteStorage(db_file=db_path)
        before = os.stat(db_path).st_mtime_ns
        lines = []

        class TempStorage(SQLiteStorage):
            def __init__(self, db_file=None):
                super().__init__(db_file=db_file or db_path)

        with mock.patch("web_app.SQLiteStorage", TempStorage), \
                mock.patch("utils.sqlite_storage.SQLiteStorage", TempStorage):
            pages = profile_web.profile(2, ["7", "all"], out=lines.append)

        text = "\n".join(lines)
        for label in ("count_job_summary", "get_job_summary", "get_description_snippets",
                      "get_application_status", "get_analysis_stats", "get_blacklisted_companies",
                      "get_employment_types", "FULL PAGE /", "FULL PAGE /?days=all"):
            self.assertIn(label, text)
        self.assertEqual(set(pages), {"7", "all"})
        self.assertEqual(os.stat(db_path).st_mtime_ns, before)  # Read-only


if __name__ == "__main__":
    unittest.main()
