"""WAL journaling: switched on by migrate(), readers and writers don't block each other."""
import logging
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from scripts import search_coverage
from utils import db_migrations
from utils.sqlite_storage import SQLiteStorage


def journal_mode(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()


class WalTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "jobs.db")

    def make_storage(self):
        with redirect_stdout(StringIO()):
            return SQLiteStorage(db_file=self.db_path)


class TestMigrateEnablesWal(WalTestCase):
    def test_new_database_ends_in_wal(self):
        self.make_storage()
        self.assertEqual(journal_mode(self.db_path), "wal")

    def test_legacy_database_in_delete_mode_is_switched_and_keeps_its_data(self):
        conn = sqlite3.connect(self.db_path)
        self.assertEqual(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
        conn.execute("CREATE TABLE keep_me (x INTEGER)")
        conn.execute("INSERT INTO keep_me VALUES (42)")
        conn.commit()
        conn.close()

        storage = self.make_storage()
        with redirect_stdout(StringIO()):
            storage.migrate()

        self.assertEqual(journal_mode(self.db_path), "wal")
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT x FROM keep_me").fetchall(), [(42,)])
        finally:
            conn.close()

    def test_running_migrate_again_changes_nothing(self):
        storage = self.make_storage()
        with redirect_stdout(StringIO()):
            self.assertEqual(storage.migrate(), [])
        self.assertEqual(journal_mode(self.db_path), "wal")

    def test_wal_file_is_emptied_at_the_end(self):
        storage = self.make_storage()
        with redirect_stdout(StringIO()):
            storage.migrate()
        wal = Path(self.db_path + "-wal")
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0)


class FailingConnection:
    """Stands in for a connection that cannot switch (database still locked)."""
    def execute(self, sql, *args):
        raise sqlite3.OperationalError("database is locked")


class TestFailureIsNotFatal(unittest.TestCase):
    def test_enable_wal_returns_false_and_logs_when_locked(self):
        with self.assertLogs(db_migrations.logger, level=logging.WARNING) as logs:
            self.assertFalse(db_migrations.enable_wal(FailingConnection()))
        self.assertIn("WAL", logs.output[0])

    def test_truncate_wal_swallows_a_locked_checkpoint(self):
        with self.assertLogs(db_migrations.logger, level=logging.WARNING):
            db_migrations.truncate_wal(FailingConnection())

    def test_migrate_still_finishes_when_wal_cannot_be_enabled(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "jobs.db")
        original = db_migrations.enable_wal
        db_migrations.enable_wal = lambda conn: False
        self.addCleanup(setattr, db_migrations, "enable_wal", original)
        with redirect_stdout(StringIO()):
            storage = SQLiteStorage(db_file=db_path)
        self.assertEqual(storage.schema_version(), db_migrations.REQUIRED_VERSION)
        self.assertEqual(journal_mode(db_path), "delete")


class TestReadersAndWriters(WalTestCase):
    def test_open_reader_does_not_block_a_commit(self):
        self.make_storage()
        reader = sqlite3.connect(self.db_path)
        writer = sqlite3.connect(self.db_path, timeout=0.2)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM job_posts").fetchone()  # Snapshot stays open
            writer.execute("INSERT INTO blacklisted_companies (company) VALUES ('Acme')")
            writer.commit()  # In the old journal mode this raised "database is locked"
            self.assertEqual(
                reader.execute("SELECT COUNT(*) FROM blacklisted_companies").fetchone()[0], 0)
        finally:
            reader.close()
            writer.close()

    def test_open_writer_does_not_block_readers(self):
        self.make_storage()
        writer = sqlite3.connect(self.db_path, isolation_level=None)
        reader = sqlite3.connect(self.db_path, timeout=0.2)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO blacklisted_companies (company) VALUES ('Acme')")
            self.assertEqual(
                reader.execute("SELECT COUNT(*) FROM blacklisted_companies").fetchone()[0], 0)
            writer.execute("COMMIT")
        finally:
            reader.close()
            writer.close()


class TestReadOnlyProbes(WalTestCase):
    def test_ping_reads_a_wal_database(self):
        self.make_storage()
        self.assertEqual(SQLiteStorage.ping(self.db_path), db_migrations.REQUIRED_VERSION)

    def test_ping_works_while_another_connection_is_writing(self):
        self.make_storage()
        writer = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            self.assertEqual(SQLiteStorage.ping(self.db_path), db_migrations.REQUIRED_VERSION)
        finally:
            writer.close()

    def test_search_coverage_reads_a_wal_database(self):
        self.make_storage()
        self.assertEqual(search_coverage.fetch_rows(self.db_path, 7), [])


if __name__ == "__main__":
    unittest.main()
