"""Consistent backup of the SQLite database, run by deploy.sh before each deploy.

Uses SQLite's online backup API, so it is safe while the web app or a scraper
has the database open, and it includes data still sitting in the -wal file.
Never copy the .db file with cp/rsync: it can be torn, and misses the WAL.

The backup is written to BACKUP_DIR as <db stem>-<UTC timestamp>.db (one
standalone file, no -wal/-shm), checked with PRAGMA quick_check, and then the
oldest backups beyond --keep are deleted. Deleting happens only after a new
backup succeeded.

Exit code 0: backup made, or skipped on purpose (no database yet, or not
enough free disk space: a full disk would break the app more than a missing
backup). Exit code 1: the backup failed; deploy.sh then aborts the deploy.

Usage:
    python -m scripts.backup_db [--db PATH] [--dir DIR] [--keep N]
"""

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.env import BACKUP_DIR, BACKUP_KEEP, DB_PATH  # noqa: E402

PAGES_PER_STEP = 1024
PAGES_SLEEP = 0.01  # Seconds between steps: lets other connections write
MARGIN_RATIO = 1.2  # Free space needed, relative to the database size
MARGIN_BYTES = 50 * 1024 * 1024
TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"


class BackupError(Exception):
    """The backup could not be made or did not verify."""


def _db_size(db_path):
    """Size of the database including its WAL (data not yet checkpointed)."""
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += os.path.getsize(str(db_path) + suffix)
        except OSError:
            pass
    return total


def _backup_files(backup_dir, stem):
    """Existing backups of this database, oldest first."""
    return sorted(Path(backup_dir).glob(f"{stem}-????????T??????Z.db"))


def rotate(backup_dir, stem, keep):
    """Delete all but the newest `keep` backups; returns the deleted paths."""
    files = _backup_files(backup_dir, stem)
    old = files[:-keep] if keep < len(files) else []
    for path in old:
        path.unlink()
    return old


def _write_backup(db_path, partial_path):
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(partial_path))
        try:
            src.backup(dst, pages=PAGES_PER_STEP, sleep=PAGES_SLEEP)
            # A standalone file: no -wal/-shm next to the backup
            dst.execute("PRAGMA journal_mode=DELETE")
            result = dst.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    if result != "ok":
        raise BackupError(f"quick_check of the backup failed: {result}")


def backup_database(db_path, backup_dir, keep, now=None):
    """Make a backup and rotate. Returns ('ok', path) or ('skipped', reason).

    Raises BackupError if the backup failed.
    """
    db_path, backup_dir = Path(db_path), Path(backup_dir)
    if not db_path.exists():
        return "skipped", f"no database at {db_path} yet"

    size = _db_size(db_path)
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(str(backup_dir)).free
    except OSError as e:
        raise BackupError(f"cannot use backup directory {backup_dir}: {e}") from e
    needed = int(size * MARGIN_RATIO) + MARGIN_BYTES
    if free < needed:
        return "skipped", (f"low disk space in {backup_dir}: {free // 2**20} MiB free, "
                           f"{needed // 2**20} MiB needed")

    stamp = (now or datetime.now(timezone.utc)).strftime(TIMESTAMP_FORMAT)
    final_path = backup_dir / f"{db_path.stem}-{stamp}.db"
    partial_path = backup_dir / f"{final_path.name}.partial"
    for leftover in backup_dir.glob("*.partial"):  # From an interrupted backup
        leftover.unlink()
    try:
        _write_backup(db_path, partial_path)
        os.chmod(str(partial_path), 0o600)
        os.replace(str(partial_path), str(final_path))
    except (sqlite3.Error, OSError, BackupError) as e:
        if partial_path.exists():
            partial_path.unlink()
        if isinstance(e, BackupError):
            raise
        raise BackupError(f"backup of {db_path} failed: {e}") from e

    rotate(backup_dir, db_path.stem, keep)
    return "ok", final_path


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Back up the SQLite database.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help="database file")
    parser.add_argument("--dir", type=Path, default=BACKUP_DIR, help="backup directory")
    parser.add_argument("--keep", type=int, default=BACKUP_KEEP,
                        help="backups to keep (default: BACKUP_KEEP)")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    return args


def main(argv=None):
    args = _parse_args(argv)
    try:
        status, detail = backup_database(args.db, args.dir, args.keep)
    except BackupError as e:
        print(f"BACKUP_FAILED {e}", file=sys.stderr)
        return 1
    if status == "ok":
        print(f"BACKUP_OK {detail} ({detail.stat().st_size // 2**20} MiB, keeping {args.keep})")
    else:
        print(f"BACKUP_SKIPPED {detail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
