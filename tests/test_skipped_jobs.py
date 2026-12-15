"""skipped_jobs: jobs taken out of the analysis queue, and scripts/skip_jobs.py."""
import logging
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO

from scripts import skip_jobs
from utils.sqlite_storage import SQLiteStorage


class SkipJobsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "jobs.db")
        with redirect_stdout(StringIO()):
            self.storage = SQLiteStorage(db_file=self.db)
        conn = sqlite3.connect(self.db)
        conn.executemany(
            "INSERT INTO job_searches (linkedin_job_id, title, company, scraped_at)"
            " VALUES (?, ?, ?, ?)",
            [("4000000001", "Java Developer", "Acme", "2026-12-15T10:00:00Z"),
             ("4000000002", "Sales Manager", "Acme", "2026-12-15T10:00:00Z"),
             ("4000000003", "Marketing Specialist", "Beta", "2026-12-15T10:00:00Z")])
        conn.commit()
        conn.close()

    def queue(self):
        return [j["linkedin_job_id"] for j in self.storage.get_jobs_without_analysis()]

    def write(self, text):
        path = os.path.join(self.tmp.name, "jobs.tsv")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path


class TestStorage(SkipJobsCase):
    def test_skipped_jobs_leave_the_queue(self):
        self.assertEqual(self.queue(), ["4000000003", "4000000002", "4000000001"])
        added = self.storage.skip_jobs(
            [("4000000002", "Sales Manager", "Acme", None),
             ("4000000003", "Marketing Specialist", "Beta", "marketing")], "sales")
        self.assertEqual(added, 2)
        self.assertEqual(self.queue(), ["4000000001"])

    def test_reason_of_the_row_wins_and_is_stored(self):
        self.storage.skip_jobs([("4000000002", "Sales Manager", "Acme", "own"),
                                ("4000000003", "Marketing", "Beta", None)], "default")
        conn = sqlite3.connect(self.db)
        rows = dict(conn.execute("SELECT linkedin_job_id, reason FROM skipped_jobs"))
        conn.close()
        self.assertEqual(rows, {"4000000002": "own", "4000000003": "default"})

    def test_skipping_twice_adds_nothing_the_second_time(self):
        job = [("4000000002", "Sales Manager", "Acme", None)]
        self.assertEqual(self.storage.skip_jobs(job, "r"), 1)
        self.assertEqual(self.storage.skip_jobs(job, "r"), 0)

    def test_an_already_analyzed_job_is_not_marked(self):
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO job_posts (linkedin_job_id) VALUES ('4000000002')")
        conn.commit()
        conn.close()
        self.assertEqual(self.storage.skip_jobs([("4000000002", "x", "y", None)], "r"), 0)

    def test_unskip_puts_them_back(self):
        self.storage.skip_jobs([("4000000002", "Sales Manager", "Acme", None)], "r")
        self.assertNotIn("4000000002", self.queue())
        self.assertEqual(self.storage.unskip_jobs(["4000000002", "4000000009"]), 1)
        self.assertIn("4000000002", self.queue())

    def test_job_searches_rows_are_untouched(self):
        self.storage.skip_jobs([("4000000002", "Sales Manager", "Acme", None)], "r")
        conn = sqlite3.connect(self.db)
        count = conn.execute("SELECT COUNT(*) FROM job_searches").fetchone()[0]
        conn.close()
        self.assertEqual(count, 3)


class TestScript(SkipJobsCase):
    def test_reads_ids_titles_and_reasons_and_flags_bad_lines(self):
        path = self.write("# comment\n4000000002\tSales Manager\tAcme\tsales\n\n"
                          "123\tshort id\tx\tr\n4000000002\tdup\tAcme\tsales\nabc\n")
        jobs, invalid = skip_jobs.read_jobs(path)
        self.assertEqual(jobs, [("4000000002", "Sales Manager", "Acme", "sales")])
        self.assertEqual([n for n, _ in invalid], [4, 6])

    def test_run_skips_and_undo_restores(self):
        path = self.write("4000000002\tSales Manager\tAcme\tsales\n4000000003\tM\tBeta\tmkt\n")
        changed, listed, invalid = skip_jobs.run(path, self.db)
        self.assertEqual((changed, listed, invalid), (2, 2, []))
        self.assertEqual(self.queue(), ["4000000001"])
        changed, _, _ = skip_jobs.run(path, self.db, undo=True)
        self.assertEqual(changed, 2)
        self.assertEqual(len(self.queue()), 3)

    def test_dry_run_changes_nothing(self):
        path = self.write("4000000002\tSales Manager\tAcme\tsales\n")
        changed, listed, _ = skip_jobs.run(path, self.db, dry_run=True)
        self.assertEqual((changed, listed), (1, 1))
        self.assertEqual(len(self.queue()), 3)

    def test_lines_without_reason_need_the_option(self):
        path = self.write("4000000002\n")
        with self.assertRaises(ValueError):
            skip_jobs.run(path, self.db)
        self.assertEqual(skip_jobs.run(path, self.db, reason="sales")[0], 1)

    def test_list_shows_reason_title_and_company(self):
        self.storage.skip_jobs([("4000000002", "Sales Manager", "Acme", "title filter: score -4.0"),
                                ("4000000003", "Marketing", "Beta", "hand")], "x")
        total, rows = skip_jobs.list_skipped(self.db, 10, "title filter%")
        self.assertEqual(total, 1)
        self.assertEqual(rows[0][:3], ("title filter: score -4.0", "Sales Manager", "Acme"))
        self.assertEqual(skip_jobs.list_skipped(self.db, 1, "%")[0], 2)

    def test_main_exit_codes(self):
        path = self.write("4000000002\tSales Manager\tAcme\tsales\n")
        with self.assertLogs(level=logging.INFO):
            self.assertEqual(skip_jobs.main([path, "--db", self.db]), 0)
        with self.assertLogs(level=logging.ERROR):
            self.assertEqual(skip_jobs.main([os.path.join(self.tmp.name, "nope.tsv"),
                                             "--db", self.db]), 1)


if __name__ == "__main__":
    unittest.main()
