"""A writer must wait for slow readers instead of failing with "database is locked".

Production incident: a deploy's migration failed at its COMMIT because the old
release's web page was reading for longer than SQLite's default 5 s lock wait."""

import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from utils import db_migrations
from utils.db_migrations import Migration
from utils.sqlite_storage import SQLiteStorage

PROJECT_ROOT = Path(__file__).resolve().parent.parent
V = db_migrations.REQUIRED_VERSION


def noop(cursor):
    cursor.execute("CREATE TABLE IF NOT EXISTS lock_test (id INTEGER)")


class TestWritersWaitForReaders(unittest.TestCase):

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, self.db_path)
        with redirect_stdout(StringIO()):
            self.storage = SQLiteStorage(db_file=self.db_path)
        # These tests are about the rollback-journal mode, where a reader blocks a commit:
        # production before the first WAL deploy, and any database that could not be
        # switched. In WAL mode readers never block (tests/test_wal.py).
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()
        self.migrations = list(db_migrations.MIGRATIONS) + [Migration(V + 1, "lock_test", noop, False)]

    def _slow_reader(self, seconds):
        """A connection that holds a read lock, like a page that is still being served."""
        ready = threading.Event()

        def read():
            conn = sqlite3.connect(self.db_path)
            conn.execute("BEGIN")
            conn.execute("SELECT COUNT(*) FROM job_posts").fetchone()
            ready.set()
            time.sleep(seconds)
            conn.rollback()
            conn.close()

        thread = threading.Thread(target=read)
        thread.start()
        self.addCleanup(thread.join)
        ready.wait()
        return thread

    def test_migrate_waits_for_a_reader_that_outlasts_a_short_timeout(self):
        self._slow_reader(1.5)
        with mock.patch("utils.sqlite_storage.BUSY_TIMEOUT", 0.3):
            with self.assertRaises(sqlite3.OperationalError) as ctx:
                self.storage.migrate(migrations=self.migrations)
        self.assertIn("locked", str(ctx.exception))
        self.assertEqual(self.storage.schema_version(), V)  # Rolled back, nothing half applied

    def test_migrate_succeeds_once_the_reader_is_done(self):
        self._slow_reader(1.5)
        started = time.time()
        with redirect_stdout(StringIO()):
            applied = self.storage.migrate(migrations=self.migrations)
        self.assertEqual(applied, [V + 1])
        self.assertGreater(time.time() - started, 1.0)  # It did wait for the reader
        self.assertEqual(self.storage.schema_version(), V + 1)

    def test_the_wait_is_long_enough_for_a_slow_page(self):
        # The page took ~5-7 s on the server before the summary table
        self.assertGreaterEqual(db_migrations.BUSY_TIMEOUT, 30)

    def test_opening_storage_while_a_writer_waits_for_its_commit_does_not_fail(self):
        # A writer waiting for a reader blocks new readers: the version check of a new
        # SQLiteStorage() must wait too, not raise
        self._slow_reader(1.5)
        results = []

        def migrate():
            with redirect_stdout(StringIO()):
                SQLiteStorage(db_file=self.db_path, ensure_schema=False).migrate(
                    migrations=self.migrations)

        writer = threading.Thread(target=migrate)
        writer.start()
        time.sleep(0.5)  # The writer is now waiting to commit
        try:
            with redirect_stdout(StringIO()):
                results.append(SQLiteStorage(db_file=self.db_path).schema_version())
        finally:
            writer.join()
        self.assertEqual(len(results), 1)


class TestEveryConnectionHasTheTimeout(unittest.TestCase):
    """A new sqlite3.connect() without `timeout=` would bring the 5 s default back."""

    FILES = ("utils/sqlite_storage.py", "utils/db_migrations.py",
             "scripts/backfill_apply_type.py", "scripts/rescore_jobs.py")

    def test_connect_calls_pass_a_timeout(self):
        missing = []
        for name in self.FILES:
            for number, line in enumerate((PROJECT_ROOT / name).read_text().splitlines(), 1):
                if re.search(r"sqlite3\.connect\(", line) and "timeout=" not in line:
                    missing.append(f"{name}:{number}: {line.strip()}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
