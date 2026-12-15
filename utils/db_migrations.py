"""Versioned schema migrations for the SQLite database.

A migration runs once: its version is recorded in `schema_migrations` in the
same transaction that applies it. Migrations are applied by the deploy
(`python -m scripts.migrate`, see deploy.sh), not by every SQLiteStorage().
The only exception is a database with no `schema_migrations` table at all
(a new database, or one from before versioning): SQLiteStorage() applies
the pending light migrations itself, which keeps tests and a first run working.

Rules for adding a migration (append to MIGRATIONS, never edit or reorder one
that has been released):

1. Backward compatible. The previous release must keep working on the new
   schema, because old and new code overlap during a deploy (the old web app
   runs until the restart) and a rollback puts the old code back on the new
   schema. So: add tables, columns (nullable or with a default) and indexes.
   Never drop, rename or change the meaning of a column or table that the
   previous release reads or writes; do that in two releases (stop using it,
   then remove it).
2. Idempotent, and lossless for the data already there.
3. One-time data fixes live inside the migration that introduces the
   column they belong to.
4. A migration that rewrites or scans a large table, or holds the write lock
   for more than a moment (the database has ~100k jobs, ~800 MB), must be
   `heavy=True`. Heavy migrations are not applied automatically: they need
   `--allow-heavy`, and that requires the scraper to be idle (the deploy holds
   the scraper lock while it migrates).
5. Views and the aggregator / company lists are not migrations: they are
   rebuilt from the code and the JSON files at every `migrate()`.
"""
import logging
import sqlite3
from collections import namedtuple
from pathlib import Path

from utils.time_utils import utc_now_iso

logger = logging.getLogger(__name__)

Migration = namedtuple("Migration", "version name apply heavy")

# Seconds a connection waits for a lock another connection holds (SQLite's default is 5).
# A writer cannot commit while a reader is reading, and from then on no new reader gets in
# until it has committed. The old web page's queries took seconds, so with the default a
# deploy's migration failed with "database is locked" at its COMMIT (and the page's own
# reads could fail while it waited). Waiting costs nothing when nothing is stuck: a lock is
# only held for as long as a query or a commit takes.
BUSY_TIMEOUT = 60


class SchemaOutdated(RuntimeError):
    """The database is behind what this code needs and was not migrated."""


class HeavyMigrationBlocked(RuntimeError):
    """A pending migration is flagged heavy and --allow-heavy was not given."""


def add_column_if_missing(cursor, table, column, definition):
    """Add a column unless it exists. Returns True if it was added."""
    cursor.execute(f"PRAGMA table_info({table})")
    if column in {row[1] for row in cursor.fetchall()}:
        return False
    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    return True


def baseline(cursor):
    """Everything that existed when migrations were versioned: tables, the
    columns added since the first release, and indexes. Idempotent, so it
    brings a database of any age (or an empty one) to version 1 without
    losing data."""
    # Table 1: Search results (linkedin_job_id is NOT unique)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS job_searches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        linkedin_job_id TEXT,
        title TEXT,
        company TEXT,
        location TEXT,
        company_url TEXT,
        search_keywords TEXT,
        search_location TEXT,
        search_experience TEXT,
        search_remote TEXT
    )
    """)

    # Table 2: Job post details (linkedin_job_id IS unique)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS job_posts (
        linkedin_job_id TEXT UNIQUE NOT NULL,
        description TEXT,
        applicant_count INTEGER,
        date_time TIMESTAMP,
        total_matches INTEGER,
        weighted_score REAL,
        matched_keywords TEXT,
        match_percentage REAL,
        employment_type TEXT,
        job_function TEXT,
        seniority_level TEXT,
        industries TEXT
    )
    """)

    # Table 3: Blacklisted companies
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS blacklisted_companies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        company TEXT UNIQUE NOT NULL,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    # Table 4: One row per search template execution
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS search_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        template_name TEXT,
        keywords TEXT,
        location TEXT,
        started_at TEXT,
        finished_at TEXT,
        jobs_found INTEGER,
        new_jobs INTEGER,
        status TEXT CHECK (status IN ('ok', 'error')),
        error TEXT
    )
    """)

    # Table 5: Aggregator / job-board companies, synced from
    # config/aggregators.json below. Separate from the manual blacklist.
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS aggregator_companies (
        company TEXT PRIMARY KEY,
        category TEXT NOT NULL,
        reason TEXT
    )
    """)

    # Table 6: Jobs I applied to (one row per linkedin_job_id)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS applications (
        linkedin_job_id TEXT PRIMARY KEY,
        applied_on TEXT NOT NULL,
        notes TEXT,
        created_at TEXT,
        updated_at TEXT
    )
    """)

    # Table 7: Companies whose ATS job boards are read (main.py --source
    # ats), synced from config/companies.json below. last_checked_at /
    # last_job_count are written by the collector, never by the sync.
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS companies (
        name TEXT PRIMARY KEY,
        ats TEXT NOT NULL,
        slug TEXT NOT NULL,
        priority TEXT,
        hires_in_ar TEXT,
        notes TEXT,
        active INTEGER DEFAULT 1,
        last_checked_at TEXT,
        last_job_count INTEGER
    )
    """)

    # Table 8: One row per execution of a scheduled application run
    # (the Claude "apply" schedule). window_from is the checkpoint the run
    # started from: started_at of the last completed run of the same name.
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS schedule_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        started_at TEXT NOT NULL,
        window_from TEXT,
        finished_at TEXT,
        status TEXT NOT NULL DEFAULT 'running'
            CHECK (status IN ('running', 'completed', 'interrupted', 'failed')),
        summary TEXT
    )
    """)

    # Table 9: Latest review outcome per job (one row per job key), so a
    # later run doesn't open the same posting again. Jobs with status
    # 'partial' / 'unprocessed' are retried (see REVIEW_RETRY_STATUSES).
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS job_reviews (
        linkedin_job_id TEXT PRIMARY KEY,
        status TEXT NOT NULL
            CHECK (status IN ('ready', 'partial', 'skipped', 'blocked', 'unprocessed')),
        reason TEXT,
        run_id INTEGER REFERENCES schedule_runs(id),
        reviewed_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """)

    # Migrations: columns added after the first release. Existing rows
    # keep NULL (ADD COLUMN does not rewrite the table).
    add_column_if_missing(cursor, 'job_searches', 'scraped_at', 'TEXT')
    add_column_if_missing(
        cursor, 'job_searches', 'search_run_id',
        'INTEGER REFERENCES search_runs(id)')
    add_column_if_missing(cursor, 'job_posts', 'scraped_at', 'TEXT')
    if add_column_if_missing(
            cursor, 'job_posts', 'applicant_count_qualifier', 'TEXT'):
        # One-time data fix, run only when the column is first added: the
        # old parser stored "Over 200 applicants" as 201. Running it on
        # every init would also rewrite genuine exact counts of 201.
        cursor.execute("""
        UPDATE job_posts
        SET applicant_count = 200, applicant_count_qualifier = 'over'
        WHERE applicant_count = 201 AND applicant_count_qualifier IS NULL
        """)
    # 'easy_apply' | 'external' | NULL (unknown); apply_url only for external
    add_column_if_missing(cursor, 'job_posts', 'apply_type', 'TEXT')
    add_column_if_missing(cursor, 'job_posts', 'apply_url', 'TEXT')
    # Hash of the keyword config that produced the score; NULL = unknown
    # (scored before versioning) or nothing scored (failed/closed fetch)
    add_column_if_missing(cursor, 'job_posts', 'scoring_version', 'TEXT')
    # Result pages fetched; 1 if the run stopped at SEARCH_MAX_PAGES with
    # more results left. NULL on runs before pagination.
    add_column_if_missing(cursor, 'search_runs', 'pages_fetched', 'INTEGER')
    add_column_if_missing(cursor, 'search_runs', 'hit_page_limit', 'INTEGER')
    # Job source: NULL = LinkedIn, else 'greenhouse' / 'lever' / 'ashby'
    # (see utils/job_keys.py). job_url: posting URL for non-LinkedIn jobs.
    add_column_if_missing(cursor, 'job_searches', 'source', 'TEXT')
    add_column_if_missing(cursor, 'job_searches', 'job_url', 'TEXT')
    # Posting date given by the source (ATS boards); NULL for LinkedIn,
    # whose date_time is close to the posting time already
    add_column_if_missing(cursor, 'job_posts', 'posted_at', 'TEXT')

    # Indexes
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_job_searches_run
    ON job_searches(search_run_id)
    """)
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_job_searches_linkedin_id
    ON job_searches(linkedin_job_id)
    """)
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_job_posts_score
    ON job_posts(weighted_score DESC)
    """)
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_job_posts_datetime
    ON job_posts(date_time DESC)
    """)
    # Makes get_employment_types() an index-only scan
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_job_posts_employment_type
    ON job_posts(employment_type)
    """)
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_schedule_runs_name_started
    ON schedule_runs(name, started_at)
    """)
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_job_reviews_run
    ON job_reviews(run_id)
    """)


def add_job_summary_cache(cursor):
    """The precomputed rows behind the job list (see utils/summary_cache.py).
    Only creates the empty table and its indexes: it is filled by
    SQLiteStorage.migrate(), right after the migrations, from the code of the
    release being deployed. Backward compatible: the previous release ignores
    the table and keeps using the views."""
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS job_summary_cache (
        linkedin_job_id TEXT PRIMARY KEY,
        title TEXT,
        company TEXT,
        location TEXT,
        date_time TEXT,
        applicant_count INTEGER,
        weighted_score REAL,
        match_percentage REAL,
        total_matches INTEGER,
        matched_keywords TEXT,
        apply_type TEXT,
        apply_url TEXT,
        seniority_level TEXT,
        applicant_count_qualifier TEXT,
        employment_type TEXT,
        industries TEXT,
        source TEXT,
        job_url TEXT,
        group_rank INTEGER NOT NULL,
        title_above INTEGER NOT NULL DEFAULT 0
    )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_summary_cache_date"
                   " ON job_summary_cache(date_time)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_summary_cache_score"
                   " ON job_summary_cache(weighted_score)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_summary_cache_group"
                   " ON job_summary_cache(title, company)")


def add_skipped_jobs(cursor):
    """Jobs whose detail page is deliberately not fetched (see SQLiteStorage.skip_jobs).
    Only creates the empty table. Backward compatible: the previous release ignores it
    and keeps fetching those jobs."""
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS skipped_jobs (
        linkedin_job_id TEXT PRIMARY KEY,
        title TEXT,
        company TEXT,
        reason TEXT NOT NULL,
        skipped_at TEXT NOT NULL
    )
    """)


def add_request_stats(cursor):
    """Hourly counts of the requests sent to LinkedIn (SQLiteStorage.add_request_stats,
    utils/http_diagnostics.py), read by /metrics. Only creates the empty table: there is
    no history to fill it from. Backward compatible: the previous release ignores it."""
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS request_stats (
        hour TEXT NOT NULL,
        kind TEXT NOT NULL,
        requests INTEGER NOT NULL DEFAULT 0,
        rate_limited INTEGER NOT NULL DEFAULT 0,
        retry_wait_seconds REAL NOT NULL DEFAULT 0,
        ok INTEGER NOT NULL DEFAULT 0,
        closed INTEGER NOT NULL DEFAULT 0,
        gave_up INTEGER NOT NULL DEFAULT 0,
        error INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (hour, kind)
    )
    """)


MIGRATIONS = [
    Migration(1, "baseline", baseline, heavy=False),
    Migration(2, "job_summary_cache", add_job_summary_cache, heavy=False),
    Migration(3, "skipped_jobs", add_skipped_jobs, heavy=False),
    Migration(4, "request_stats", add_request_stats, heavy=False),
    # Append new migrations here (see the rules above), e.g.
    # Migration(5, "add_foo_column", add_foo_column, heavy=False),
]


def validate(migrations):
    """Versions must be 1, 2, 3... with no gaps or repeats."""
    versions = [m.version for m in migrations]
    if versions != list(range(1, len(migrations) + 1)):
        raise ValueError(f"migration versions must be 1..N in order, got {versions}")


validate(MIGRATIONS)
REQUIRED_VERSION = MIGRATIONS[-1].version


def current_version(db_file):
    """Highest applied version; 0 if the file, the table or any row is missing.
    Never creates the file."""
    if not Path(db_file).exists():
        return 0
    conn = sqlite3.connect(str(db_file), timeout=BUSY_TIMEOUT)
    try:
        return applied_version(conn)
    finally:
        conn.close()


def applied_version(conn):
    """Highest applied version on an open connection; 0 if there is none."""
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.OperationalError:  # No such table
        return 0
    return row[0] or 0


def pending(db_file, migrations=None):
    """Migrations not applied yet, in order."""
    version = current_version(db_file)
    return [m for m in (migrations or MIGRATIONS) if m.version > version]


def run_migrations(conn, migrations=None, allow_heavy=False):
    """Apply the pending migrations, each in its own IMMEDIATE transaction.

    `conn` must be in autocommit mode (isolation_level=None). The applied
    version is re-read inside the transaction, so concurrent callers (the
    deploy and a cron run on a legacy database) apply each migration once.
    A failing migration is rolled back and not recorded; the ones before it
    stay applied. Returns the versions applied by this call.

    Raises HeavyMigrationBlocked, before applying anything, if a pending
    migration is heavy and allow_heavy is False.
    """
    migrations = migrations or MIGRATIONS
    validate(migrations)
    cursor = conn.cursor()
    blocked = [m for m in migrations
               if m.heavy and m.version > applied_version(conn)]
    if blocked and not allow_heavy:
        names = ", ".join(f"{m.version} {m.name}" for m in blocked)
        raise HeavyMigrationBlocked(
            f"heavy migrations pending ({names}): run "
            f"`python -m scripts.migrate --allow-heavy` with the scraper idle")

    applied = []
    for migration in migrations:
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                " version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
                " applied_at TEXT NOT NULL, heavy INTEGER NOT NULL DEFAULT 0)")
            if migration.version <= applied_version(conn):
                cursor.execute("COMMIT")
                continue
            migration.apply(cursor)
            cursor.execute(
                "INSERT INTO schema_migrations (version, name, applied_at, heavy)"
                " VALUES (?, ?, ?, ?)",
                (migration.version, migration.name, utc_now_iso(), int(migration.heavy)))
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        applied.append(migration.version)
    return applied


def enable_wal(conn):
    """Switch the database to WAL journaling; returns True if it is in WAL mode.

    The mode is stored in the file, so every later connection (scraper, web
    app, scripts, and the previous release on a rollback) uses it with no
    change. WAL lets readers and writers run at once instead of blocking each
    other. It is not a migration: the switch cannot run inside a transaction,
    and failing to switch must not fail a deploy (it is retried at the next
    one). `conn` must be in autocommit mode (isolation_level=None).
    """
    try:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    except sqlite3.OperationalError as e:  # e.g. still locked after BUSY_TIMEOUT
        logger.warning("Could not switch the database to WAL mode (%s); "
                       "it keeps its current journal mode", e)
        return False
    if mode.lower() != "wal":
        logger.warning("Database stayed in journal mode %s instead of WAL", mode)
        return False
    return True


def truncate_wal(conn):
    """Checkpoint and empty the -wal file (it keeps its size after a big write
    otherwise). Best effort: a reader holding the log just leaves it as is."""
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    except sqlite3.OperationalError as e:
        logger.warning("WAL checkpoint skipped (%s)", e)
