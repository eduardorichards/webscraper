"""Tests for scripts/search_coverage.py (temp database)."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

from scripts import search_coverage
from utils.sqlite_storage import SQLiteStorage


class SearchCoverageTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "jobs.db")
        with redirect_stdout(StringIO()):
            self.storage = SQLiteStorage(db_file=self.db)

    def _run(self, name, found, new, pages, hit, status="ok"):
        run_id = self.storage.start_search_run(name, name, "Argentina")
        self.storage.finish_search_run(
            run_id, jobs_found=found, new_jobs=new, status=status,
            pages_fetched=pages, hit_page_limit=hit)
        return run_id

    def _main(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = search_coverage.main(["--db", self.db] + list(args))
        return code, out.getvalue(), err.getvalue()

    def test_counts_runs_at_the_limit_per_search(self):
        for _ in range(3):
            self._run("Java AR", 90, 5, 4, 1)
        self._run("Java AR", 40, 2, 2, 0)
        for _ in range(4):
            self._run("Python AR", 20, 1, 1, 0)

        rows = search_coverage.fetch_rows(self.db, 7)
        by_name = {r[0]: r for r in rows}
        self.assertEqual(by_name["Java AR"][1:3], (4, 3))      # runs, at limit
        self.assertEqual(by_name["Python AR"][1:3], (4, 0))
        self.assertEqual(rows[0][0], "Java AR")                # Worst first
        self.assertEqual(by_name["Java AR"][4], 90)            # max found

    def test_report_flags_searches_and_gives_a_lower_bound(self):
        for _ in range(3):
            self._run("Java AR", 90, 5, 4, 1)
        self._run("Java AR", 40, 2, 2, 0)
        for _ in range(4):
            self._run("Python AR", 20, 1, 1, 0)
        code, out, _ = self._main()
        self.assertEqual(code, 0)
        self.assertIn("Java AR", out)
        self.assertRegex(out, r"Java AR\s+4\s+3\s+75%")
        self.assertRegex(out, r"Python AR\s+4\s+0\s+0%")
        self.assertIn("3 of 8 runs (38%)", out)
        self.assertIn("at least 30 jobs unfetched", out)
        self.assertIn("* at the limit in 25% or more of their runs: Java AR", out)

    def test_nothing_flagged_when_pages_are_enough(self):
        for _ in range(5):
            self._run("Java AR", 30, 3, 3, 0)
        _, out, _ = self._main()
        self.assertIn("No search is at the limit", out)
        self.assertNotIn("Consider a higher", out)

    def test_ignores_failed_runs_old_runs_and_runs_without_page_data(self):
        self._run("Java AR", 90, 5, 4, 1, status="error")
        self._run("Legacy", 10, 1, None, None)  # Before pagination
        old = self._run("Old", 90, 5, 4, 1)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE search_runs SET started_at = '2020-01-01T00:00:00Z' WHERE id = ?", (old,))
        conn.commit()
        conn.close()
        code, out, _ = self._main()
        self.assertEqual(code, 0)
        self.assertIn("No search runs with page data in the last 7 days", out)

    def test_days_window(self):
        run = self._run("Java AR", 90, 5, 4, 1)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE search_runs SET started_at = strftime('%Y-%m-%dT%H:%M:%SZ','now','-3 days') "
                     "WHERE id = ?", (run,))
        conn.commit()
        conn.close()
        self.assertEqual(len(search_coverage.fetch_rows(self.db, 7)), 1)
        self.assertEqual(search_coverage.fetch_rows(self.db, 2), [])

    def test_is_read_only(self):
        self._run("Java AR", 90, 5, 4, 1)
        before = os.stat(self.db).st_mtime_ns
        self._main()
        self.assertEqual(os.stat(self.db).st_mtime_ns, before)
        self.assertEqual(len(search_coverage.fetch_rows(self.db, 7)), 1)

    def test_unreadable_database_is_reported(self):
        code, _, err = self._main_with_db(os.path.join(self.tmp.name, "missing.db"))
        self.assertEqual(code, 1)
        self.assertIn("Cannot read", err)

    def _main_with_db(self, db):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = search_coverage.main(["--db", db])
        return code, out.getvalue(), err.getvalue()

    def test_invalid_days_is_rejected(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as ctx:
            search_coverage.main(["--db", self.db, "--days", "0"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
