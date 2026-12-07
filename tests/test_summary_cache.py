"""Tests for job_summary_cache (utils/summary_cache.py): the precomputed rows
behind the job list must show exactly what the views show, and stay current."""

import os
import random
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from scraper.models.match_result import MatchResult
from utils import db_migrations, summary_cache
from utils.sqlite_storage import SQLiteStorage

TITLES = ["Java Developer", "Senior Java Developer", "QA Automation Engineer", "Backend Engineer",
          "Jr Python Developer", "DevOps Lead", "Data Engineer", "Software Developer"]
COMPANIES = ["Acme", "Globex", "Initech", "Umbrella", "Hooli", "Feed Co", None]
SENIORITY = [None, "Entry level", "Associate", "Mid-Senior level", "Director", "Not Applicable"]
EMPLOYMENT = ["Full-time", "Part-time", "Contract", "", None]
KEYWORDS = ["Java", "Python,SQL", "AWS", "Java,AWS", "JavaScript", None]
APPLY = [None, "easy_apply", "external"]
SOURCES = [None, None, None, "greenhouse", "lever"]


class CacheTestCase(unittest.TestCase):

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.db_path)
        with redirect_stdout(StringIO()):
            self.storage = SQLiteStorage(db_file=self.db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.addCleanup(self.conn.close)

    def _add_job(self, job_id, title="Dev", company="Acme", location="Remote", applicants=10,
                 score=10.0, date_time="2026-11-01T10:00:00Z", hits=1, **posts):
        """A job_searches row (hits of them) and its job_posts row, raw SQL."""
        for n in range(hits):
            self.conn.execute(
                "INSERT INTO job_searches (linkedin_job_id, title, company, location, source, job_url)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, title, company, location, posts.pop("source", None) if n == 0 else None,
                 posts.pop("job_url", None) if n == 0 else None))
        columns = dict(date_time=date_time, applicant_count=applicants, weighted_score=score,
                       match_percentage=25.0, total_matches=3, matched_keywords="Java",
                       employment_type="Full-time", seniority_level="Entry level",
                       apply_type=None, applicant_count_qualifier=None)
        columns.update(posts)
        self.conn.execute(
            "INSERT INTO job_posts (linkedin_job_id, %s) VALUES (?, %s)"
            % (", ".join(columns), ", ".join("?" * len(columns))),
            [job_id] + list(columns.values()))
        self.conn.commit()

    def _rows(self, **filters):
        filters.setdefault("days", None)
        return self.storage.get_job_summary(unique=True, per_page=None, **filters)

    def _ids(self, **filters):
        return [row["linkedin_job_id"] for row in self._rows(**filters)]

    def _cache_dump(self):
        return self.conn.execute(
            f"SELECT * FROM {summary_cache.TABLE} ORDER BY linkedin_job_id").fetchall()


class TestRules(CacheTestCase):

    def test_keeps_the_two_lowest_applicant_counts_per_title_and_company(self):
        for job_id, applicants in (("1001", 50), ("1002", 10), ("1003", 30)):
            self._add_job(job_id, applicants=applicants)
        self.storage.refresh_job_summary()
        self.assertEqual(sorted(self._ids()), ["1002", "1003"])
        # A new job with fewer applicants pushes the 30 out
        self._add_job("1004", applicants=5)
        self.storage.refresh_job_summary(["1004"])
        self.assertEqual(sorted(self._ids()), ["1002", "1004"])
        ranks = dict(self.conn.execute(
            f"SELECT linkedin_job_id, group_rank FROM {summary_cache.TABLE}"))
        self.assertEqual(ranks, {"1004": 1, "1002": 2, "1003": 3, "1001": 4})

    def test_unknown_applicant_count_ranks_last_and_ties_go_by_id(self):
        self._add_job("2001", applicants=None)
        self._add_job("2002", applicants=7)
        self._add_job("2003", applicants=7)
        self.storage.refresh_job_summary()
        self.assertEqual(sorted(self._ids()), ["2002", "2003"])

    def test_groups_are_per_title_and_company_with_nulls_grouped(self):
        for job_id in ("3001", "3002", "3003"):
            self._add_job(job_id, title="Same", company=None, applicants=int(job_id))
        self._add_job("3004", title="Same", company="Acme", applicants=1)
        self.storage.refresh_job_summary()
        self.assertEqual(sorted(self._ids()), ["3001", "3002", "3004"])

    def test_columns_come_from_the_first_hit_like_the_views(self):
        self._add_job("4001", title="First title", location="Argentina")
        self.conn.execute("INSERT INTO job_searches (linkedin_job_id, title, company, location)"
                          " VALUES ('4001', 'Later title', 'Acme', 'Chile')")
        self.conn.commit()
        self.storage.refresh_job_summary()
        row = self._rows()[0]
        self.assertEqual((row["title"], row["location"]), ("First title", "Argentina"))
        view_row = self.storage.get_job_summary(unique=True, cache=False, days=None)[0]
        self.assertEqual((view_row["title"], view_row["location"]), ("First title", "Argentina"))

    def test_posted_at_replaces_date_time_and_columns_match_the_views(self):
        self._add_job("5001", posted_at="2026-10-01T00:00:00Z", source="lever",
                      job_url="https://jobs.lever.co/x/5001")
        self.storage.refresh_job_summary()
        row = self._rows()[0]
        self.assertEqual(row["date_time"], "2026-10-01T00:00:00Z")
        self.assertEqual((row["source"], row["job_url"]), ("lever", "https://jobs.lever.co/x/5001"))
        self.assertEqual(list(row), list(summary_cache.COLUMNS))  # Same shape as the views
        self.assertEqual(row, self.storage.get_job_summary(unique=True, cache=False, days=None)[0])

    def test_jobs_without_a_search_hit_are_not_listed(self):
        self.conn.execute("INSERT INTO job_posts (linkedin_job_id, date_time, weighted_score)"
                          " VALUES ('6001', '2026-11-01T10:00:00Z', 5)")
        self.conn.commit()
        self.storage.refresh_job_summary()
        self.assertEqual(self._ids(), [])

    def test_title_above_level_is_precomputed(self):
        self._add_job("7001", title="Senior Java Developer", seniority_level=None)
        self._add_job("7002", title="Java Developer", seniority_level=None)
        self._add_job("7003", title="Sr Java Developer (Jr welcome)", seniority_level=None)
        self.storage.refresh_job_summary()
        self.assertEqual(sorted(self._ids(hide_above_level=False)), ["7001", "7002", "7003"])
        self.assertEqual(sorted(self._ids(hide_above_level=True)), ["7002", "7003"])
        flags = dict(self.conn.execute(
            f"SELECT linkedin_job_id, title_above FROM {summary_cache.TABLE}"))
        self.assertEqual(flags, {"7001": 1, "7002": 0, "7003": 0})


class TestStaysCurrent(CacheTestCase):

    def _result(self, job_id, score=10.0, applicants=5, title_company=None):
        result = MatchResult(linkedin_job_id=job_id)
        result.description = "d"
        result.weighted_score = score
        result.applicant_count = applicants
        result.date_time = "2026-11-01T10:00:00Z"
        result.matched_keywords = ["Java"]
        return result

    def _search_hit(self, job_id, title="Dev", company="Acme"):
        self.conn.execute("INSERT INTO job_searches (linkedin_job_id, title, company, location)"
                          " VALUES (?, ?, ?, 'Remote')", (job_id, title, company))
        self.conn.commit()

    def test_save_job_analysis_shows_the_job_at_once_and_updates_it(self):
        self._search_hit("8001")
        self.assertEqual(self._ids(), [])  # Searched, not analyzed yet
        self.storage.save_job_analysis(self._result("8001", score=11.0))
        self.assertEqual([r["weighted_score"] for r in self._rows()], [11.0])
        self.storage.save_job_analysis(self._result("8001", score=99.0))  # Re-analysis
        self.assertEqual([r["weighted_score"] for r in self._rows()], [99.0])

    def test_save_job_analysis_reranks_the_group(self):
        for job_id, applicants in (("8101", 50), ("8102", 40)):
            self._search_hit(job_id)
            self.storage.save_job_analysis(self._result(job_id, applicants=applicants))
        self._search_hit("8103")
        self.storage.save_job_analysis(self._result("8103", applicants=1))
        self.assertEqual(sorted(self._ids()), ["8102", "8103"])

    def test_refresh_of_a_job_whose_title_changed_fixes_both_groups(self):
        for job_id, applicants in (("8201", 1), ("8202", 2), ("8203", 3)):
            self._add_job(job_id, title="Dev", applicants=applicants)
        self.storage.refresh_job_summary()
        self.assertEqual(sorted(self._ids()), ["8201", "8202"])
        # 8201 turns out to be a different posting: it leaves the group of 3
        self.conn.execute("UPDATE job_searches SET title = 'Other' WHERE linkedin_job_id = '8201'")
        self.conn.commit()
        self.storage.refresh_job_summary(["8201"])
        self.assertEqual(sorted(self._ids()), ["8201", "8202", "8203"])

    def test_refresh_after_a_raw_update(self):
        self._add_job("8301", score=5.0)
        self.storage.refresh_job_summary()
        self.conn.execute("UPDATE job_posts SET weighted_score = 77, apply_type = 'external'"
                          " WHERE linkedin_job_id = '8301'")
        self.conn.commit()
        self.assertEqual(self._rows()[0]["weighted_score"], 5.0)  # Stale until refreshed
        self.storage.refresh_job_summary(["8301"])
        self.assertEqual((self._rows()[0]["weighted_score"], self._rows()[0]["apply_type"]),
                         (77, "external"))

    def test_refresh_of_unknown_ids_and_empty_list_is_harmless(self):
        self._add_job("8401")
        self.storage.refresh_job_summary()
        self.storage.refresh_job_summary(["nope"])
        self.storage.refresh_job_summary([])
        self.assertEqual(self._ids(), ["8401"])

    def test_refresh_handles_more_ids_than_one_chunk(self):
        for n in range(summary_cache.CHUNK + 40):
            self._add_job("9%05d" % n, title="T%d" % n, applicants=n)
        self.storage.refresh_job_summary()
        self.conn.execute("UPDATE job_posts SET weighted_score = 55")
        self.conn.commit()
        self.storage.refresh_job_summary(["9%05d" % n for n in range(summary_cache.CHUNK + 40)])
        self.assertEqual({r["weighted_score"] for r in self._rows()}, {55})
        self.assertEqual(self.storage.count_job_summary(unique=True, days=None),
                         summary_cache.CHUNK + 40)

    def test_a_failed_refresh_leaves_the_cache_as_it_was(self):
        self._add_job("8501", score=1.0)
        self.storage.refresh_job_summary()
        before = self._cache_dump()
        self.conn.execute("UPDATE job_posts SET weighted_score = 2")
        self.conn.commit()
        with mock.patch.object(summary_cache, "rebuild", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.storage.refresh_job_summary()
        self.assertEqual(self._cache_dump(), before)

    def test_incremental_refreshes_equal_a_full_rebuild(self):
        """Random inserts, updates and re-titlings, each followed by a partial
        refresh; the table must equal what a full rebuild produces."""
        for seed in range(6):
            rng = random.Random(seed)
            self.conn.execute("DELETE FROM job_posts")
            self.conn.execute("DELETE FROM job_searches")
            self.conn.commit()
            self.storage.refresh_job_summary()
            ids = []
            for step in range(120):
                action = rng.choice(["add", "add", "add", "score", "retitle", "applicants", "hit"])
                if action == "add" or not ids:
                    job_id = "%d%04d" % (seed + 1, step)
                    self._add_job(job_id, title=rng.choice(TITLES), company=rng.choice(COMPANIES),
                                  applicants=rng.choice([None] + list(range(40))),
                                  score=float(rng.randint(0, 90)), hits=rng.randint(1, 2))
                    ids.append(job_id)
                    touched = [job_id]
                else:
                    job_id = rng.choice(ids)
                    if action == "score":
                        self.conn.execute("UPDATE job_posts SET weighted_score = ? WHERE linkedin_job_id = ?",
                                          (float(rng.randint(0, 90)), job_id))
                    elif action == "applicants":
                        self.conn.execute("UPDATE job_posts SET applicant_count = ? WHERE linkedin_job_id = ?",
                                          (rng.choice([None] + list(range(40))), job_id))
                    elif action == "retitle":
                        self.conn.execute("UPDATE job_searches SET title = ?, company = ?"
                                          " WHERE id = (SELECT MIN(id) FROM job_searches WHERE linkedin_job_id = ?)",
                                          (rng.choice(TITLES), rng.choice(COMPANIES), job_id))
                    else:  # A later hit never changes the row (the first hit is shown)
                        self.conn.execute("INSERT INTO job_searches (linkedin_job_id, title, company)"
                                          " VALUES (?, 'Other', 'Other')", (job_id,))
                    self.conn.commit()
                    touched = [job_id]
                self.storage.refresh_job_summary(touched)
            incremental = self._cache_dump()
            self.storage.refresh_job_summary()
            self.assertEqual(self._cache_dump(), incremental, "seed %d" % seed)


class TestEquivalenceWithTheViews(CacheTestCase):
    """The same filters and sorts on the view and on the table, ids and all columns."""

    def setUp(self):
        super().setUp()
        rng = random.Random(7)
        now_days = ["2026-11-%02dT10:00:00Z" % d for d in range(1, 29)]
        for n in range(260):
            self._add_job(
                "4%09d" % n, title=rng.choice(TITLES), company=rng.choice(COMPANIES),
                location=rng.choice(["Remote", "Buenos Aires, Argentina", "Latin America", None]),
                applicants=n * 3 + rng.randint(0, 2),  # Distinct: the choice of the two kept is unambiguous
                score=float(rng.randint(0, 90)), date_time=rng.choice(now_days),
                match_percentage=float(rng.randint(0, 100)), total_matches=rng.randint(0, 9),
                matched_keywords=rng.choice(KEYWORDS), employment_type=rng.choice(EMPLOYMENT),
                seniority_level=rng.choice(SENIORITY), apply_type=rng.choice(APPLY),
                applicant_count_qualifier=rng.choice([None, "under", "over"]),
                source=rng.choice(SOURCES), hits=rng.randint(1, 3))
        for table_row in (("Feed Co", "job_board", "feed"),):
            self.conn.execute("INSERT OR IGNORE INTO aggregator_companies VALUES (?, ?, ?)", table_row)
        self.conn.execute("INSERT INTO blacklisted_companies (company) VALUES ('Umbrella')")
        for job_id in ("4%09d" % 3, "4%09d" % 40):
            self.conn.execute("INSERT INTO applications (linkedin_job_id, applied_on) VALUES (?, '2026-11-14')",
                              (job_id,))
        self.conn.commit()
        self.storage.refresh_job_summary()

    FILTERS = [
        {}, {"min_score": 40}, {"max_score": 30}, {"min_match": 50},
        {"days": 7}, {"days": 30}, {"hours": 24 * 20}, {"location": "argentina"}, {"search": "java"},
        {"search": "acme"}, {"employment_types": ["Full-time", "Contract"]},
        {"keywords": ["Java"]}, {"keywords": ["Java", "AWS"]}, {"under_25": True},
        {"hide_blacklisted": True}, {"hide_aggregators": True}, {"hide_above_level": True},
        {"apply_type": "easy_apply"}, {"apply_type": "unknown"}, {"source": "linkedin"},
        {"source": "lever"}, {"applied": "hide"}, {"applied": "only"},
        {"hide_blacklisted": True, "hide_aggregators": True, "hide_above_level": True, "applied": "hide",
         "min_score": 20, "days": 14, "source": "linkedin"},
    ]

    def _both(self, **kwargs):
        filters = dict(days=None)
        filters.update(kwargs)
        via_view = self.storage.get_job_summary(unique=True, cache=False, per_page=None, **filters)
        via_cache = self.storage.get_job_summary(unique=True, cache=True, per_page=None, **filters)
        return via_view, via_cache, filters

    def test_filters(self):
        for filters in self.FILTERS:
            with self.subTest(filters=filters):
                via_view, via_cache, merged = self._both(**filters)
                self.assertEqual(via_cache, via_view)
                self.assertEqual(
                    self.storage.count_job_summary(unique=True, cache=True, **merged),
                    self.storage.count_job_summary(unique=True, cache=False, **merged))

    def test_every_sort_and_page(self):
        for sort in SQLiteStorage.SORT_COLUMNS:
            for direction in SQLiteStorage.SORT_DIRECTIONS:
                for page in (1, 3):
                    with self.subTest(sort=sort, direction=direction, page=page):
                        kwargs = dict(days=None, sort=sort, direction=direction, page=page, per_page=25)
                        self.assertEqual(
                            self.storage.get_job_summary(unique=True, cache=True, **kwargs),
                            self.storage.get_job_summary(unique=True, cache=False, **kwargs))

    def test_shows_fewer_rows_than_jobs_so_the_dedup_is_exercised(self):
        via_view, via_cache, _ = self._both()
        total = self.conn.execute("SELECT COUNT(*) FROM job_posts").fetchone()[0]
        self.assertLess(len(via_cache), total)
        self.assertEqual(len(via_cache), len(via_view))

    def test_the_views_are_still_there_for_the_non_unique_list(self):
        self.assertEqual(self.storage.count_job_summary(unique=False, days=None),
                         self.conn.execute("SELECT COUNT(*) FROM job_posts").fetchone()[0])


class TestFallbackAndMigration(CacheTestCase):

    def test_empty_cache_with_jobs_falls_back_to_the_view_when_allowed(self):
        self._add_job("1001")  # Raw insert, never refreshed: the cache is empty
        with mock.patch.object(SQLiteStorage, "SUMMARY_VIEW_FALLBACK", True):
            self.assertEqual(self._ids(), ["1001"])
            self.assertEqual(self.storage.count_job_summary(unique=True, days=None), 1)
        self.assertEqual(self._ids(), [])  # The tests run with the fallback off: stale is visible
        self.storage.refresh_job_summary()
        self.assertEqual(self._ids(), ["1001"])

    def test_migrate_rebuilds_the_cache_from_the_data(self):
        self._add_job("1101")
        self._add_job("1102", title="Other")
        self.assertEqual(self._ids(), [])
        with redirect_stdout(StringIO()):
            self.storage.migrate()
        self.assertEqual(sorted(self._ids()), ["1101", "1102"])

    def test_migration_creates_the_table_and_indexes_and_is_light_and_repeatable(self):
        migration = db_migrations.MIGRATIONS[1]
        self.assertEqual((migration.version, migration.name, migration.heavy),
                         (2, "job_summary_cache", False))
        names = {r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE tbl_name = 'job_summary_cache'")}
        self.assertTrue({"job_summary_cache", "idx_summary_cache_date",
                         "idx_summary_cache_score", "idx_summary_cache_group"} <= names)
        cursor = self.conn.cursor()
        migration.apply(cursor)  # Idempotent
        migration.apply(cursor)

    def test_cache_columns_start_with_the_views_columns(self):
        columns = [r[1] for r in self.conn.execute("PRAGMA table_info(job_summary_cache)")]
        self.assertEqual(columns[:len(summary_cache.COLUMNS)], list(summary_cache.COLUMNS))
        self.assertEqual(columns[len(summary_cache.COLUMNS):], ["group_rank", "title_above"])
        view_columns = [r[1] for r in self.conn.execute("PRAGMA table_info(job_summary_unique)")]
        self.assertEqual(view_columns, list(summary_cache.COLUMNS))

    def test_the_previous_release_view_queries_still_work(self):
        # Rollback safety: the views and their columns are untouched
        self._add_job("1201")
        self.assertEqual(len(self.conn.execute("SELECT * FROM job_summary_unique").fetchall()), 1)


if __name__ == "__main__":
    unittest.main()
