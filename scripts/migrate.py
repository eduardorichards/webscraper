"""Apply pending database migrations. Run by deploy.sh before a release goes live.

Migrations are versioned and run once (table `schema_migrations`); see the
rules in utils/db_migrations.py. The views and the aggregator / company lists
are refreshed on every run.

Exit codes: 0 done (or nothing to do), 1 failed (the failing migration is rolled
back and not recorded), 2 a heavy migration is pending and --allow-heavy was not
given (nothing was applied).

Heavy migrations also need the scraper to be idle. deploy.sh holds the scraper
lock while it migrates and passes --assume-idle; run by hand, --allow-heavy takes
the lock itself and refuses to run while a scraper, a backfill or a deploy is
active.

Usage:
    python -m scripts.migrate --status
    python -m scripts.migrate [--allow-heavy [--assume-idle]]
"""

import argparse
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.env import DB_PATH, LOG_DIR  # noqa: E402
from utils import db_migrations  # noqa: E402
from utils.sqlite_storage import SQLiteStorage  # noqa: E402

logger = logging.getLogger(__name__)

LOCK_FILE = LOG_DIR / "scraper.lock"
EXIT_OK, EXIT_FAILED, EXIT_HEAVY_BLOCKED = 0, 1, 2


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Apply pending database migrations.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help="database file")
    parser.add_argument("--status", action="store_true",
                        help="show the applied version and the pending migrations, change nothing")
    parser.add_argument("--allow-heavy", action="store_true",
                        help="also apply migrations flagged heavy (needs the scraper idle)")
    parser.add_argument("--assume-idle", action="store_true",
                        help="the caller holds the scraper lock (deploy.sh): don't take it")
    return parser.parse_args(argv)


def _status(db_file, migrations):
    version = db_migrations.current_version(db_file)
    todo = db_migrations.pending(db_file, migrations)
    print(f"Schema version {version}; this code needs {migrations[-1].version}")
    for m in todo:
        print(f"  pending: {m.version} {m.name}{' (heavy)' if m.heavy else ''}")
    if not todo:
        print("  nothing pending")


def main(argv=None, lock_path=LOCK_FILE, migrations=None):
    """Returns the process exit code."""
    args = _parse_args(argv)
    migrations = migrations or db_migrations.MIGRATIONS
    if args.status:
        _status(args.db, migrations)
        return EXIT_OK

    todo = db_migrations.pending(args.db, migrations)
    heavy = [m for m in todo if m.heavy]
    if heavy and not args.allow_heavy:
        names = ", ".join(f"{m.version} {m.name}" for m in heavy)
        print(f"MIGRATE_BLOCKED heavy migrations pending ({names}): "
              f"run with --allow-heavy while the scraper is idle", file=sys.stderr)
        return EXIT_HEAVY_BLOCKED

    locked = False
    if heavy and not args.assume_idle:
        # The same locks as run_scraper.sh and the backfill (searches and analysis)
        from scripts.backfill_apply_type import (
            LockHeld, acquire_both, deploy_pending_pid)
        pending_pid = deploy_pending_pid(lock_path)
        if pending_pid is not None:
            print(f"MIGRATE_BLOCKED a deploy is pending (PID {pending_pid})", file=sys.stderr)
            return EXIT_HEAVY_BLOCKED
        try:
            acquire_both(lock_path)
        except LockHeld as e:
            print(f"MIGRATE_BLOCKED {e}", file=sys.stderr)
            return EXIT_HEAVY_BLOCKED
        locked = True

    try:
        storage = SQLiteStorage(db_file=args.db, ensure_schema=False)
        applied = storage.migrate(allow_heavy=args.allow_heavy, migrations=migrations)
    except Exception as e:
        logger.exception("Migration failed")
        print(f"MIGRATE_FAILED {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_FAILED
    finally:
        if locked:
            from scripts.backfill_apply_type import release_both
            release_both(lock_path)

    version = storage.schema_version()
    if applied:
        print(f"MIGRATE_OK applied {applied}, schema version {version}")
    else:
        print(f"MIGRATE_OK nothing to apply, schema version {version}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
