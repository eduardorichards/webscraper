"""Tests for scripts/migrate.py (temp database and lock)."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from scripts import migrate
from utils import db_migrations
from utils.db_migrations import Migration
from utils.sqlite_storage import SQLiteStorage

# The real migrations are 1..V; these add one more after them
V = db_migrations.REQUIRED_VERSION
REAL = list(db_migrations.MIGRATIONS)
HEAVY = REAL + [Migration(V + 1, 'big_rewrite', lambda cursor: None, True)]
LIGHT = REAL + [Migration(V + 1, 'noop', lambda cursor: None, False)]


class MigrateScriptTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, 'jobs.db')
        self.lock = Path(self.tmp.name) / 'logs' / 'scraper.lock'
        self.lock.parent.mkdir()

    def _run(self, *args, migrations=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = migrate.main(['--db', self.db] + list(args),
                                lock_path=self.lock, migrations=migrations)
        return code, out.getvalue(), err.getvalue()

    def _version(self):
        return db_migrations.current_version(self.db)

    def _at_current_version(self):
        with redirect_stdout(StringIO()):
            SQLiteStorage(db_file=self.db)

    def test_applies_pending_migrations_on_a_new_database(self):
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertIn('MIGRATE_OK applied %s' % list(range(1, V + 1)), out)
        self.assertEqual(self._version(), V)

    def test_nothing_to_do_when_up_to_date(self):
        self._at_current_version()
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertIn('nothing to apply, schema version %d' % V, out)

    def test_status_changes_nothing(self):
        code, out, _ = self._run('--status', migrations=LIGHT)
        self.assertEqual(code, 0)
        self.assertIn('Schema version 0; this code needs %d' % (V + 1), out)
        self.assertIn('pending: 1 baseline', out)
        self.assertFalse(os.path.exists(self.db))

    def test_heavy_migration_is_blocked_without_the_flag(self):
        self._at_current_version()
        code, _, err = self._run(migrations=HEAVY)
        self.assertEqual(code, 2)
        self.assertIn('MIGRATE_BLOCKED', err)
        self.assertEqual(self._version(), V)

    def test_heavy_migration_by_hand_takes_and_releases_the_scraper_lock(self):
        self._at_current_version()
        seen = []
        heavy = REAL + [Migration(V + 1, 'big_rewrite',
                                     lambda cursor: seen.append(self.lock.read_text().strip()), True)]
        code, out, _ = self._run('--allow-heavy', migrations=heavy)
        self.assertEqual(code, 0, out)
        self.assertEqual(seen, [str(os.getpid())])  # Held while it ran
        self.assertFalse(self.lock.exists())  # And released
        self.assertEqual(self._version(), V + 1)

    def test_heavy_migration_by_hand_holds_both_locks(self):
        self._at_current_version()
        analysis = self.lock.parent / 'analysis.lock'
        seen = []
        heavy = REAL + [Migration(V + 1, 'big_rewrite',
                                     lambda cursor: seen.append((self.lock.exists(), analysis.exists())), True)]
        code, out, _ = self._run('--allow-heavy', migrations=heavy)
        self.assertEqual(code, 0, out)
        self.assertEqual(seen, [(True, True)])
        self.assertFalse(self.lock.exists() or analysis.exists())

    def test_heavy_migration_refuses_while_an_analysis_runs(self):
        self._at_current_version()
        analysis = self.lock.parent / 'analysis.lock'
        analysis.write_text('%d\n' % os.getpid())  # Alive
        code, _, err = self._run('--allow-heavy', migrations=HEAVY)
        self.assertEqual(code, 2)
        self.assertIn('MIGRATE_BLOCKED', err)
        self.assertEqual(self._version(), V)
        self.assertFalse(self.lock.exists())  # It did not keep the scraper lock either
        self.assertEqual(analysis.read_text().strip(), str(os.getpid()))

    def test_heavy_migration_refuses_while_a_scraper_holds_the_lock(self):
        self._at_current_version()
        self.lock.write_text('%d\n' % os.getpid())  # Alive
        code, _, err = self._run('--allow-heavy', migrations=HEAVY)
        self.assertEqual(code, 2)
        self.assertIn('MIGRATE_BLOCKED', err)
        self.assertEqual(self._version(), V)
        self.assertEqual(self.lock.read_text().strip(), str(os.getpid()))  # Untouched

    def test_heavy_migration_refuses_while_a_deploy_is_pending(self):
        self._at_current_version()
        (self.lock.parent / 'deploy.pending').write_text('%d 2026-12-06T10:00:00Z\n' % os.getpid())
        code, _, err = self._run('--allow-heavy', migrations=HEAVY)
        self.assertEqual(code, 2)
        self.assertIn('a deploy is pending', err)

    def test_assume_idle_is_for_the_deploy_that_holds_the_lock(self):
        self._at_current_version()
        self.lock.write_text('%d\n' % os.getpid())  # deploy.sh's worker holds it
        code, out, _ = self._run('--allow-heavy', '--assume-idle', migrations=HEAVY)
        self.assertEqual(code, 0, out)
        self.assertEqual(self._version(), V + 1)
        self.assertEqual(self.lock.read_text().strip(), str(os.getpid()))  # Not ours to remove

    def test_light_migrations_do_not_need_the_lock(self):
        self._at_current_version()
        self.lock.write_text('%d\n' % os.getpid())
        code, _, _ = self._run(migrations=LIGHT)
        self.assertEqual(code, 0)
        self.assertEqual(self._version(), V + 1)

    def test_failure_exits_one_and_keeps_the_previous_version(self):
        self._at_current_version()

        def boom(cursor):
            raise RuntimeError('boom')

        code, _, err = self._run(migrations=REAL + [Migration(V + 1, 'broken', boom, False)])
        self.assertEqual(code, 1)
        self.assertIn('MIGRATE_FAILED RuntimeError: boom', err)
        self.assertEqual(self._version(), V)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0], V)
        conn.close()


if __name__ == '__main__':
    unittest.main()
