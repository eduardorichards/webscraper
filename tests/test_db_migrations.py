"""Tests for the versioned schema migrations (utils/db_migrations.py and
SQLiteStorage.migrate / the init check)."""

import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from utils import db_migrations
from utils.db_migrations import (
    HeavyMigrationBlocked, Migration, SchemaOutdated, baseline, validate)
from utils.sqlite_storage import SQLiteStorage


# The real migrations are 1..V; the tests append their own after them
V = db_migrations.REQUIRED_VERSION
ALL = list(range(1, V + 1))


def add_widget_column(cursor):
    db_migrations.add_column_if_missing(cursor, 'job_posts', 'widget', 'TEXT')


def failing_migration(cursor):
    cursor.execute("CREATE TABLE half_done (id INTEGER)")
    raise RuntimeError("boom")


class MigrationTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, 'jobs.db')
        self.agg_path = os.path.join(self.tmp.name, 'aggregators.json')
        with open(self.agg_path, 'w') as f:
            f.write('{"categories": {"job_board": "x"}, "companies": '
                    '[{"company": "Feed A", "category": "job_board", "reason": "r"}]}')

    def _storage(self, **kwargs):
        with redirect_stdout(StringIO()):
            return SQLiteStorage(db_file=self.db_path, aggregators_file=self.agg_path, **kwargs)

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _versions(self):
        return [r[0] for r in self._query("SELECT version FROM schema_migrations ORDER BY version")]

    def _columns(self, table):
        return {r[1] for r in self._query(f"PRAGMA table_info({table})")}


class TestVersioning(MigrationTestCase):

    def test_new_database_is_migrated_to_the_current_version(self):
        storage = self._storage()
        self.assertEqual(self._versions(), ALL)
        self.assertEqual(storage.schema_version(), db_migrations.REQUIRED_VERSION)
        name, applied_at, heavy = self._query(
            "SELECT name, applied_at, heavy FROM schema_migrations")[0]
        self.assertEqual((name, heavy), ('baseline', 0))
        self.assertRegex(applied_at, r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
        views = {r[0] for r in self._query("SELECT name FROM sqlite_master WHERE type='view'")}
        self.assertEqual(views, {'job_summary', 'job_summary_unique'})

    def test_init_does_not_migrate_an_up_to_date_database(self):
        self._storage()
        with mock.patch.object(SQLiteStorage, 'migrate') as migrate:
            self._storage()
        migrate.assert_not_called()

    def test_init_does_not_refresh_views_or_sync_lists_but_migrate_does(self):
        storage = self._storage()
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM aggregator_companies")
        conn.execute("DROP VIEW job_summary_unique")
        conn.commit()
        conn.close()

        self._storage()  # A plain init leaves them alone
        self.assertEqual(self._query("SELECT * FROM aggregator_companies"), [])
        self.assertEqual(self._query(
            "SELECT name FROM sqlite_master WHERE name='job_summary_unique'"), [])

        with redirect_stdout(StringIO()):
            storage.migrate()  # The deploy step does
        self.assertEqual(len(self._query("SELECT * FROM aggregator_companies")), 1)
        self.assertEqual(len(self._query(
            "SELECT name FROM sqlite_master WHERE name='job_summary_unique'")), 1)
        self.assertEqual(self._versions(), ALL)  # Not re-recorded

    def test_database_behind_the_code_is_refused_not_migrated(self):
        self._storage()
        with mock.patch.object(db_migrations, 'REQUIRED_VERSION', V + 1):
            with self.assertRaises(SchemaOutdated) as ctx:
                self._storage()
        self.assertIn('scripts.migrate', str(ctx.exception))
        self.assertEqual(self._versions(), ALL)

    def test_database_ahead_of_the_code_is_fine(self):
        # Rolled-back code on a schema a newer release migrated
        self._storage()
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO schema_migrations VALUES (%d, 'from_the_future', 'x', 0)" % (V + 5))
        conn.commit()
        conn.close()
        storage = self._storage()
        self.assertEqual(storage.schema_version(), V + 5)

    def test_unversioned_legacy_database_gets_the_baseline_without_data_loss(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE job_searches (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                     " linkedin_job_id TEXT, title TEXT, company TEXT, location TEXT,"
                     " company_url TEXT, search_keywords TEXT, search_location TEXT,"
                     " search_experience TEXT, search_remote TEXT)")
        conn.execute("INSERT INTO job_searches (linkedin_job_id, title) VALUES ('1', 'Dev')")
        conn.commit()
        conn.close()
        self._storage()
        self.assertEqual(self._versions(), ALL)
        self.assertEqual(self._query("SELECT linkedin_job_id, title FROM job_searches"),
                         [('1', 'Dev')])
        self.assertIn('source', self._columns('job_searches'))

    def test_current_version_does_not_create_the_file(self):
        self.assertEqual(db_migrations.current_version(self.db_path), 0)
        self.assertFalse(os.path.exists(self.db_path))


class TestRunMigrations(MigrationTestCase):

    def _list(self, *extra):
        return list(db_migrations.MIGRATIONS) + list(extra)

    def test_new_migration_is_applied_once(self):
        storage = self._storage()
        migrations = self._list(Migration(V + 1, 'add_widget', add_widget_column, False))
        with redirect_stdout(StringIO()):
            self.assertEqual(storage.migrate(migrations=migrations), [V + 1])
            self.assertEqual(storage.migrate(migrations=migrations), [])
        self.assertEqual(self._versions(), ALL + [V + 1])
        self.assertIn('widget', self._columns('job_posts'))

    def test_failing_migration_is_rolled_back_and_not_recorded(self):
        storage = self._storage()
        migrations = self._list(Migration(V + 1, 'broken', failing_migration, False))
        with self.assertRaises(RuntimeError):
            storage.migrate(migrations=migrations)
        self.assertEqual(self._versions(), ALL)
        self.assertEqual(self._query(
            "SELECT name FROM sqlite_master WHERE name='half_done'"), [])

    def test_earlier_migrations_stay_when_a_later_one_fails(self):
        storage = self._storage()
        migrations = self._list(Migration(V + 1, 'add_widget', add_widget_column, False),
                                Migration(V + 2, 'broken', failing_migration, False))
        with self.assertRaises(RuntimeError):
            storage.migrate(migrations=migrations)
        self.assertEqual(self._versions(), ALL + [V + 1])

    def test_heavy_migration_is_blocked_without_allow_heavy_and_nothing_is_applied(self):
        storage = self._storage()
        migrations = self._list(Migration(V + 1, 'light', add_widget_column, False),
                                Migration(V + 2, 'big_rewrite', lambda c: None, True))
        with self.assertRaises(HeavyMigrationBlocked) as ctx:
            storage.migrate(migrations=migrations)
        self.assertIn('%d big_rewrite' % (V + 2), str(ctx.exception))
        self.assertEqual(self._versions(), ALL)  # Not even the light one before it

    def test_heavy_migration_runs_with_allow_heavy_and_is_flagged(self):
        storage = self._storage()
        migrations = self._list(Migration(V + 1, 'big_rewrite', lambda c: None, True))
        with redirect_stdout(StringIO()):
            self.assertEqual(storage.migrate(allow_heavy=True, migrations=migrations), [V + 1])
        self.assertEqual(self._query("SELECT heavy FROM schema_migrations WHERE version=%d" % (V + 1)),
                         [(1,)])

    def test_concurrent_migrations_apply_each_version_once(self):
        errors = []

        def run():
            try:
                with redirect_stdout(StringIO()):
                    SQLiteStorage(db_file=self.db_path, aggregators_file=self.agg_path,
                                  ensure_schema=False).migrate()
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self._versions(), ALL)

    def test_pending(self):
        self._storage()
        migrations = self._list(Migration(V + 1, 'add_widget', add_widget_column, False))
        self.assertEqual([m.version for m in db_migrations.pending(self.db_path, migrations)], [V + 1])
        self.assertEqual(db_migrations.pending(self.db_path), [])


class TestValidate(unittest.TestCase):

    def test_versions_must_be_consecutive_from_one(self):
        validate([Migration(1, 'a', None, False), Migration(2, 'b', None, False)])
        for bad in ([Migration(2, 'a', None, False)],
                    [Migration(1, 'a', None, False), Migration(3, 'c', None, False)],
                    [Migration(1, 'a', None, False), Migration(1, 'b', None, False)]):
            with self.assertRaises(ValueError):
                validate(bad)

    def test_real_migrations_are_valid(self):
        validate(db_migrations.MIGRATIONS)
        self.assertEqual(db_migrations.REQUIRED_VERSION, len(db_migrations.MIGRATIONS))


if __name__ == '__main__':
    unittest.main()
