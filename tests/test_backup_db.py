"""Tests for scripts/backup_db.py (temp database and backup directory)."""

import os
import sqlite3
import tempfile
import unittest
from collections import namedtuple
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from scripts import backup_db
from scripts.backup_db import BackupError, backup_database, rotate

Usage = namedtuple("Usage", "total used free")
START = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)


class BackupTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "jobs_master.db"
        self.backups = self.dir / "backups"

    def _create_db(self, rows=3, wal=False):
        conn = sqlite3.connect(str(self.db))
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")  # Keep the rows in the -wal file
        conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO t (v) VALUES (?)", [("row%d" % i,) for i in range(rows)])
        conn.commit()
        return conn

    def _rows(self, path):
        conn = sqlite3.connect(str(path))
        try:
            return [r[0] for r in conn.execute("SELECT v FROM t ORDER BY id")]
        finally:
            conn.close()

    def _names(self):
        return sorted(p.name for p in self.backups.iterdir())


class TestBackup(BackupTestCase):

    def test_backup_has_the_data_and_a_timestamped_name(self):
        self._create_db().close()
        status, path = backup_database(self.db, self.backups, 5, now=START)
        self.assertEqual(status, "ok")
        self.assertEqual(path.name, "jobs_master-20261206T100000Z.db")
        self.assertEqual(self._rows(path), ["row0", "row1", "row2"])
        self.assertEqual(self._names(), ["jobs_master-20261206T100000Z.db"])
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")

    def test_includes_data_still_in_the_wal(self):
        conn = self._create_db(wal=True)  # Connection stays open: rows live in the -wal
        self.assertGreater(os.path.getsize(str(self.db) + "-wal"), 0)
        try:
            status, path = backup_database(self.db, self.backups, 5, now=START)
        finally:
            conn.close()
        self.assertEqual(status, "ok")
        self.assertEqual(self._rows(path), ["row0", "row1", "row2"])
        # One standalone file: nothing else next to it
        self.assertEqual(self._names(), ["jobs_master-20261206T100000Z.db"])

    def test_backup_while_another_connection_has_the_db_open(self):
        conn = self._create_db()
        try:
            status, path = backup_database(self.db, self.backups, 5, now=START)
        finally:
            conn.close()
        self.assertEqual(status, "ok")
        self.assertEqual(len(self._rows(path)), 3)

    def test_no_database_is_skipped(self):
        status, reason = backup_database(self.db, self.backups, 5, now=START)
        self.assertEqual(status, "skipped")
        self.assertIn("no database", reason)
        self.assertFalse(self.backups.exists())

    def test_leftover_partial_file_is_removed(self):
        self._create_db().close()
        self.backups.mkdir()
        (self.backups / "jobs_master-20260101T000000Z.db.partial").write_text("junk")
        backup_database(self.db, self.backups, 5, now=START)
        self.assertEqual(self._names(), ["jobs_master-20261206T100000Z.db"])

    def test_failure_raises_and_leaves_no_partial_file(self):
        self._create_db().close()
        with mock.patch.object(backup_db, "_write_backup",
                               side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(BackupError):
                backup_database(self.db, self.backups, 5, now=START)
        self.assertEqual(self._names(), [])

    def test_failed_quick_check_raises_and_keeps_old_backups(self):
        self._create_db().close()
        backup_database(self.db, self.backups, 1, now=START)
        with mock.patch.object(backup_db, "_write_backup",
                               side_effect=BackupError("quick_check of the backup failed")):
            with self.assertRaises(BackupError):
                backup_database(self.db, self.backups, 1, now=START + timedelta(hours=1))
        self.assertEqual(self._names(), ["jobs_master-20261206T100000Z.db"])


class TestRotation(BackupTestCase):

    def test_keeps_the_newest_n(self):
        self._create_db().close()
        for hour in range(7):
            backup_database(self.db, self.backups, 5, now=START + timedelta(hours=hour))
        self.assertEqual(self._names(), [
            "jobs_master-20261206T120000Z.db", "jobs_master-20261206T130000Z.db",
            "jobs_master-20261206T140000Z.db", "jobs_master-20261206T150000Z.db",
            "jobs_master-20261206T160000Z.db"])

    def test_rotate_ignores_other_files(self):
        self.backups.mkdir()
        for name in ("jobs_master-20260101T000000Z.db", "jobs_master-20260102T000000Z.db",
                     "other-20260101T000000Z.db", "notes.txt"):
            (self.backups / name).write_text("x")
        deleted = rotate(self.backups, "jobs_master", 1)
        self.assertEqual([p.name for p in deleted], ["jobs_master-20260101T000000Z.db"])
        self.assertEqual(self._names(), ["jobs_master-20260102T000000Z.db",
                                         "notes.txt", "other-20260101T000000Z.db"])


class TestLowDisk(BackupTestCase):

    def test_skipped_without_deleting_old_backups(self):
        self._create_db().close()
        backup_database(self.db, self.backups, 1, now=START)
        with mock.patch("scripts.backup_db.shutil.disk_usage",
                        return_value=Usage(100, 100, 1024)):
            status, reason = backup_database(self.db, self.backups, 1,
                                             now=START + timedelta(hours=1))
        self.assertEqual(status, "skipped")
        self.assertIn("low disk space", reason)
        self.assertEqual(self._names(), ["jobs_master-20261206T100000Z.db"])

    def test_space_needed_grows_with_the_database_and_its_wal(self):
        conn = self._create_db(rows=50, wal=True)
        try:
            size = os.path.getsize(self.db) + os.path.getsize(str(self.db) + "-wal")
            just_short = int(size * backup_db.MARGIN_RATIO) + backup_db.MARGIN_BYTES - 1
            with mock.patch("scripts.backup_db.shutil.disk_usage",
                            return_value=Usage(0, 0, just_short)):
                status, _ = backup_database(self.db, self.backups, 5, now=START)
            self.assertEqual(status, "skipped")
            with mock.patch("scripts.backup_db.shutil.disk_usage",
                            return_value=Usage(0, 0, just_short + 1)):
                status, _ = backup_database(self.db, self.backups, 5, now=START)
            self.assertEqual(status, "ok")
        finally:
            conn.close()


class TestMain(BackupTestCase):

    def _main(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = backup_db.main(["--db", str(self.db), "--dir", str(self.backups)] + list(args))
        return code, out.getvalue()

    def test_ok(self):
        self._create_db().close()
        code, out = self._main("--keep", "2")
        self.assertEqual(code, 0)
        self.assertIn("BACKUP_OK", out)

    def test_skipped_exits_zero(self):
        code, out = self._main()
        self.assertEqual(code, 0)
        self.assertIn("BACKUP_SKIPPED", out)

    def test_failure_exits_one(self):
        self._create_db().close()
        with mock.patch.object(backup_db, "backup_database", side_effect=BackupError("boom")):
            code, _ = self._main()
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
