"""SQLite storage for job search results with duplicate prevention."""
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

from config.env import DB_PATH
from config.settings import TARGET_SENIORITY_LEVELS
from utils import db_migrations, summary_cache
from utils.aggregators import load_aggregators
from utils.companies import load_companies
from utils.http_diagnostics import STAT_FIELDS
from utils.job_keys import LINKEDIN, LINKEDIN_JOB_BASE_URL, LINKEDIN_KEY_SQL, SOURCES  # noqa: F401
from utils.seniority import levels_above, title_above_level
from utils.time_utils import utc_now_iso


BUSY_TIMEOUT = db_migrations.BUSY_TIMEOUT  # See there: every connection here waits this long for a lock


class SQLiteStorage:
    # While job_summary_cache has no rows although there are jobs, the unique
    # list reads the view instead (right after the migration that created the
    # table). The tests turn this off: a writer that forgot to refresh the cache
    # must fail them, not pass through the view.
    SUMMARY_VIEW_FALLBACK = True

    def __init__(self, db_file=None, aggregators_file=None, companies_file=None,
                 ensure_schema=True):
        if db_file is None:
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            db_file = DB_PATH

        self.db_file = Path(db_file)
        # None = config/aggregators.json
        self.aggregators_file = aggregators_file
        # None = config/companies.json
        self.companies_file = companies_file
        if ensure_schema:  # scripts/migrate.py opens the database as it is
            self._ensure_schema_ready()

    def _ensure_schema_ready(self):
        """Check the schema version; don't migrate an up-to-date database.

        Version 0 (no schema_migrations table: a new database, or one from
        before versioning) is migrated here, which is what a first run and the
        tests need. A versioned database that is behind this code was not
        migrated by the deploy and is refused instead of changed on the fly; a
        newer one is fine (migrations are backward compatible, see
        utils/db_migrations.py).
        """
        version = db_migrations.current_version(self.db_file)
        if version == 0:
            self.migrate()
        elif version < db_migrations.REQUIRED_VERSION:
            raise db_migrations.SchemaOutdated(
                f"{self.db_file} is at schema version {version}, this code needs "
                f"{db_migrations.REQUIRED_VERSION}: run `python -m scripts.migrate`")

    def migrate(self, allow_heavy=False, migrations=None):
        """Apply the pending migrations, then refresh the views and sync the
        aggregator / company lists (these three come from the code and the
        JSON files, so they are redone every time this runs, not versioned),
        and rebuild the job list table (utils/summary_cache.py) from the data.
        Also switches the database to WAL journaling (db_migrations.enable_wal;
        a failure to switch is only logged) and empties the -wal file at the end.

        Run by the deploy (scripts/migrate.py) and for a version-0 database.
        Returns the versions applied. Heavy migrations need allow_heavy=True
        and the scraper idle.
        """
        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT, isolation_level=None)
        cursor = conn.cursor()
        try:
            applied = db_migrations.run_migrations(conn, migrations, allow_heavy)
            db_migrations.enable_wal(conn)  # Before the rebuild below, which writes a lot
            cursor.execute("BEGIN IMMEDIATE")
            try:
                self._refresh_views(cursor)
                self._sync_aggregators(cursor)
                self._sync_companies(cursor)
                summary_cache.rebuild(cursor)
                cursor.execute("COMMIT")
            except Exception:
                cursor.execute("ROLLBACK")
                raise
            db_migrations.truncate_wal(conn)
        finally:
            conn.close()
        if applied:
            print(f"✅ SQLite database migrated to version {max(applied)}: {self.db_file}")
        return applied

    def schema_version(self):
        """Highest applied migration (0 if none)."""
        return db_migrations.current_version(self.db_file)

    def _refresh_views(self, cursor):
        """Recreate the summary views (repeatable: run by migrate())."""
        # View: combined job data for display. date_time is the source's
        # posting date when known (ATS jobs), else when the job was analyzed.
        cursor.execute("DROP VIEW IF EXISTS job_summary")
        cursor.execute("""
        CREATE VIEW job_summary AS
        SELECT
            jp.linkedin_job_id,
            js.title,
            js.company,
            js.location,
            COALESCE(jp.posted_at, jp.date_time) AS date_time,
            jp.applicant_count,
            jp.weighted_score,
            jp.match_percentage,
            jp.total_matches,
            jp.matched_keywords,
            jp.apply_type,
            jp.apply_url,
            jp.seniority_level,
            jp.applicant_count_qualifier,
            jp.employment_type,
            jp.industries,
            js.source,
            js.job_url
        FROM job_posts jp
        INNER JOIN job_searches js ON js.linkedin_job_id = jp.linkedin_job_id
        GROUP BY jp.linkedin_job_id
        ORDER BY jp.weighted_score DESC
        """)

        # Deduplicated view: max 2 per (title, company)
        cursor.execute("DROP VIEW IF EXISTS job_summary_unique")
        cursor.execute("""
        CREATE VIEW job_summary_unique AS
        SELECT linkedin_job_id, title, company, location, date_time,
               applicant_count, weighted_score, match_percentage,
               total_matches, matched_keywords, apply_type, apply_url,
               seniority_level, applicant_count_qualifier, employment_type,
               industries, source, job_url
        FROM (
            SELECT *,
                ROW_NUMBER() OVER (
                    PARTITION BY title, company
                    ORDER BY
                        CASE WHEN applicant_count IS NULL THEN 1 ELSE 0 END,
                        applicant_count ASC
                ) as row_num
            FROM job_summary
        )
        WHERE row_num <= 2
        ORDER BY weighted_score DESC
        """)

    def _sync_aggregators(self, cursor):
        """Make aggregator_companies match the data file (idempotent).

        Inserts new companies, updates changed category/reason, and deletes
        companies no longer listed. Unchanged rows aren't written.
        """
        entries = load_aggregators(self.aggregators_file)
        for company, category, reason in entries:
            cursor.execute(
                "INSERT OR IGNORE INTO aggregator_companies (company, category, reason)"
                " VALUES (?, ?, ?)", (company, category, reason))
            cursor.execute(
                "UPDATE aggregator_companies SET category = ?, reason = ?"
                " WHERE company = ? AND (category IS NOT ? OR reason IS NOT ?)",
                (category, reason, company, category, reason))
        companies = [company for company, _, _ in entries]
        placeholders = ", ".join("?" * len(companies))
        cursor.execute(
            f"DELETE FROM aggregator_companies WHERE company NOT IN ({placeholders})",
            companies)

    def _sync_companies(self, cursor):
        """Make companies match the data file (idempotent).

        Inserts new companies, updates changed config fields, and deletes
        companies no longer listed. last_checked_at / last_job_count are
        never touched for listed companies.
        """
        entries = load_companies(self.companies_file)
        fields = ('ats', 'slug', 'priority', 'hires_in_ar', 'notes', 'active')
        for entry in entries:
            values = [entry[f] if f != 'active' else int(entry[f]) for f in fields]
            cursor.execute(
                "INSERT OR IGNORE INTO companies (name, %s) VALUES (?, %s)"
                % (", ".join(fields), ", ".join("?" * len(fields))),
                [entry['name']] + values)
            cursor.execute(
                "UPDATE companies SET %s WHERE name = ? AND (%s)"
                % (", ".join("%s = ?" % f for f in fields),
                   " OR ".join("%s IS NOT ?" % f for f in fields)),
                values + [entry['name']] + values)
        names = [entry['name'] for entry in entries]
        placeholders = ", ".join("?" * len(names))
        cursor.execute(f"DELETE FROM companies WHERE name NOT IN ({placeholders})", names)

    def get_companies(self, active_only=True):
        """Companies to read ATS boards from, as dicts, in data-file order
        (rowid) so the list order is the reading order."""
        query = "SELECT * FROM companies"
        if active_only:
            query += " WHERE active = 1"
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query + " ORDER BY rowid").fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def mark_company_checked(self, name, job_count):
        """Record when a company's board was last read and how many postings
        it returned (0 for errors and empty boards)."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.execute(
            "UPDATE companies SET last_checked_at = ?, last_job_count = ? WHERE name = ?",
            (utc_now_iso(), job_count, name))
        conn.commit()
        conn.close()

    def is_aggregator(self, company):
        """True if the company is in aggregator_companies."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        row = conn.execute("SELECT 1 FROM aggregator_companies WHERE company = ?",
                           (company,)).fetchone()
        conn.close()
        return row is not None

    def job_key_exists(self, key):
        """True if the key has a job_searches or a job_posts row."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        row = conn.execute(
            "SELECT 1 FROM job_searches WHERE linkedin_job_id = ?"
            " UNION ALL SELECT 1 FROM job_posts WHERE linkedin_job_id = ? LIMIT 1",
            (key, key)).fetchone()
        conn.close()
        return row is not None

    def add_ats_job(self, job, search_run_id=None, scraped_at=None):
        """Insert the job_searches row of an ATS posting (an AtsJob)."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.execute("""
            INSERT INTO job_searches (
                linkedin_job_id, title, company, location, search_keywords,
                search_location, search_remote, scraped_at, search_run_id,
                source, job_url
            ) VALUES (?, ?, ?, ?, 'ats', ?, ?, ?, ?, ?, ?)
        """, (job.key, job.title, job.company, job.location_raw, job.slug,
              'Yes' if job.remote else 'No', scraped_at or utc_now_iso(),
              search_run_id, job.source, job.job_url))
        conn.commit()
        conn.close()

    def get_aggregator_companies(self):
        """Return [{'company', 'category', 'reason'}] sorted by company."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT company, category, reason FROM aggregator_companies"
            " ORDER BY company ASC").fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def start_search_run(self, template_name, keywords, location):
        """Insert a search_runs row for a template execution; return its id.

        status/finished_at stay NULL until finish_search_run() is called, so
        a row left that way means the run was interrupted.
        """
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO search_runs (template_name, keywords, location, started_at)
            VALUES (?, ?, ?, ?)
        """, (template_name, keywords, location, utc_now_iso()))
        run_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return run_id

    def last_ok_run_starts(self):
        """{template_name: started_at} of each template's newest ok run."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        try:
            return dict(conn.execute(
                "SELECT template_name, MAX(started_at) FROM search_runs "
                "WHERE status = 'ok' AND template_name NOT LIKE 'ats:%' "
                "GROUP BY template_name"))
        finally:
            conn.close()

    def finish_search_run(self, run_id, jobs_found, new_jobs, status, error=None,
                          pages_fetched=None, hit_page_limit=None):
        """Record the outcome of a search run ('ok' or 'error')."""
        if hit_page_limit is not None:
            hit_page_limit = int(bool(hit_page_limit))
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.execute("""
            UPDATE search_runs
            SET finished_at = ?, jobs_found = ?, new_jobs = ?, status = ?, error = ?,
                pages_fetched = ?, hit_page_limit = ?
            WHERE id = ?
        """, (utc_now_iso(), jobs_found, new_jobs, status, error,
              pages_fetched, hit_page_limit, run_id))
        conn.commit()
        conn.close()

    def add_request_stats(self, kind, counts, hour=None):
        """Add LinkedIn request counts to request_stats (see utils/http_diagnostics.py).

        kind: 'search' | 'detail'; counts: {column: amount} for columns in STAT_FIELDS
        (others raise ValueError); hour: bucket, default the current UTC hour
        (`YYYY-MM-DDTHH:00:00Z`)."""
        unknown = set(counts) - set(STAT_FIELDS)
        if unknown:
            raise ValueError(f"unknown request_stats columns: {sorted(unknown)}")
        if hour is None:
            hour = utc_now_iso()[:13] + ":00:00Z"
        columns = [c for c in STAT_FIELDS if counts.get(c)]
        if not columns:
            return
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        try:
            with conn:
                conn.execute("INSERT OR IGNORE INTO request_stats (hour, kind) VALUES (?, ?)",
                             (hour, kind))
                conn.execute(
                    "UPDATE request_stats SET "
                    + ", ".join(f"{c} = {c} + ?" for c in columns)
                    + " WHERE hour = ? AND kind = ?",
                    [counts[c] for c in columns] + [hour, kind])
        finally:
            conn.close()

    def get_search_runs(self, limit=50):
        """Return the most recent search runs, newest first."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM search_runs ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def append_jobs(self, jobs, search_config, search_run_id=None, scraped_at=None):
        """Insert search results into job_searches table.

        Returns:
            int: number of new jobs, i.e. distinct linkedin_job_ids in `jobs`
            not already present in job_searches before this call.
        """
        if not jobs:
            print("No jobs to append to SQLite database")
            return 0

        if scraped_at is None:
            scraped_at = utc_now_iso()

        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT, isolation_level=None)
        cursor = conn.cursor()

        # Count new IDs in the same transaction as the insert
        cursor.execute("BEGIN IMMEDIATE")
        try:
            new_ids = set()
            for job_id in {job.linkedin_job_id for job in jobs if job.linkedin_job_id}:
                cursor.execute(
                    "SELECT 1 FROM job_searches WHERE linkedin_job_id = ? LIMIT 1",
                    (job_id,)
                )
                if cursor.fetchone() is None:
                    new_ids.add(job_id)

            added = 0
            for job in jobs:
                cursor.execute("""
                INSERT INTO job_searches (
                    linkedin_job_id, title, company, location, company_url,
                    search_keywords, search_location, search_experience, search_remote,
                    scraped_at, search_run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    job.linkedin_job_id,
                    job.title,
                    job.company,
                    job.location,
                    job.company_url,
                    search_config.keywords,
                    search_config.location,
                    ','.join(map(str, search_config.experience_levels)) if search_config.experience_levels else '',
                    'Yes' if search_config.remote else 'No',
                    scraped_at,
                    search_run_id,
                ))
                added += 1

            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        print(f"✅ Added {added} search results to SQLite database "
              f"({len(new_ids)} new jobs)")
        return len(new_ids)

    def get_total_jobs(self):
        """Get total number of unique linkedin_job_ids in searches."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()

        cursor.execute("SELECT COUNT(DISTINCT linkedin_job_id) FROM job_searches")
        total = cursor.fetchone()[0]

        conn.close()
        return total

    def get_stats(self):
        """Get statistics about stored jobs."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()

        cursor.execute("SELECT COUNT(DISTINCT linkedin_job_id) FROM job_searches")
        total_jobs = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(DISTINCT company) FROM job_searches")
        unique_companies = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(DISTINCT location) FROM job_searches")
        unique_locations = cursor.fetchone()[0]

        conn.close()
        return {
            'total_jobs': total_jobs,
            'unique_companies': unique_companies,
            'unique_locations': unique_locations,
            'file_path': self.db_file
        }

    # Candidate jobs for detail scraping: LinkedIn IDs only (other sources
    # are scored when collected), max 2 IDs per (title, company), the first
    # ones seen, without a job_posts row yet
    _PENDING_JOBS_SQL = """
        WITH unique_jobs AS (
            SELECT linkedin_job_id, title, company,
                ROW_NUMBER() OVER (
                    PARTITION BY title, company
                    ORDER BY id ASC
                ) as row_num
            FROM job_searches
            WHERE """ + LINKEDIN_KEY_SQL.format(col="linkedin_job_id") + """
            GROUP BY linkedin_job_id
        )
        SELECT uj.linkedin_job_id, uj.title, uj.company
        FROM unique_jobs uj
        LEFT JOIN job_posts jp ON uj.linkedin_job_id = jp.linkedin_job_id
        WHERE uj.row_num <= 2
          AND jp.linkedin_job_id IS NULL
          AND uj.linkedin_job_id NOT IN (SELECT linkedin_job_id FROM skipped_jobs)
    """
    _AGGREGATOR_CLAUSE = "uj.company IN (SELECT company FROM aggregator_companies)"

    def skip_jobs(self, jobs, reason):
        """Take jobs out of the analysis queue: their detail page is never fetched.

        jobs: iterable of (linkedin_job_id, title, company, reason or None); a row's own
        reason wins over `reason`. Already skipped jobs and jobs that already have a
        job_posts row are left alone. Returns the number of jobs added. Reversible with
        unskip_jobs(); nothing else is touched (the job_searches rows stay)."""
        now = utc_now_iso()
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        try:
            added = 0
            for job_id, title, company, own_reason in jobs:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO skipped_jobs"
                    " (linkedin_job_id, title, company, reason, skipped_at)"
                    " SELECT ?, ?, ?, ?, ?"
                    " WHERE NOT EXISTS (SELECT 1 FROM job_posts WHERE linkedin_job_id = ?)",
                    (job_id, title, company, own_reason or reason, now, job_id))
                added += cursor.rowcount
            conn.commit()
            return added
        finally:
            conn.close()

    def unskip_jobs(self, job_ids):
        """Put skipped jobs back in the queue; returns how many were skipped."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        try:
            removed = 0
            for job_id in job_ids:
                removed += conn.execute(
                    "DELETE FROM skipped_jobs WHERE linkedin_job_id = ?", (job_id,)).rowcount
            conn.commit()
            return removed
        finally:
            conn.close()

    def get_jobs_without_analysis(self, exclude_aggregators=True):
        """
        Get distinct linkedin_job_ids that haven't been analyzed yet.
        Returns max 2 per (title, company) pair to avoid analyzing excessive duplicates.

        Newest first: LinkedIn IDs grow with time, so the numeric ID, descending, puts
        the freshest postings (the ones worth applying to) ahead of a backlog. The
        analysis stops after ANALYSIS_MAX_MINUTES per pass, and the rest waits. Old IDs
        that are not 10 digits (historical junk) sort last.

        With exclude_aggregators (default), jobs from aggregator_companies are
        left out: their search hits are kept but their pages aren't fetched.
        """
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        query = self._PENDING_JOBS_SQL
        if exclude_aggregators:
            query += f" AND NOT {self._AGGREGATOR_CLAUSE}"
        cursor.execute(query + " ORDER BY CAST(uj.linkedin_job_id AS INTEGER) DESC")

        rows = cursor.fetchall()
        conn.close()
        return [dict(row) for row in rows]

    @staticmethod
    def queue_stats(db_file):
        """(jobs waiting for their detail fetch, unix seconds of the oldest one's first
        search hit or None) for the metrics. The same queue as get_jobs_without_analysis()
        (aggregators excluded), read-only. Scans job_searches: seconds on the full
        production history, so callers cache it."""
        query = (
            "SELECT COUNT(*), MIN(first_seen) FROM ("
            " SELECT uj.linkedin_job_id AS id,"
            "  (SELECT MIN(js.scraped_at) FROM job_searches js"
            "   WHERE js.linkedin_job_id = uj.linkedin_job_id) AS first_seen"
            " FROM (" + SQLiteStorage._PENDING_JOBS_SQL.replace(
                "SELECT uj.linkedin_job_id, uj.title, uj.company",
                "SELECT uj.linkedin_job_id, uj.company") + " AND NOT "
            + SQLiteStorage._AGGREGATOR_CLAUSE + ") uj)")
        uri = Path(db_file).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT)
        try:
            pending, oldest = conn.execute(query).fetchone()
        finally:
            conn.close()
        oldest_seconds = None
        if oldest:
            oldest_seconds = datetime.strptime(oldest, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp()
        return pending, oldest_seconds

    def count_skipped_aggregator_jobs(self, since=None):
        """Count unanalyzed aggregator jobs that get_jobs_without_analysis()
        leaves out, i.e. detail fetches skipped.

        since: UTC ISO timestamp; only jobs first seen in a search at or
        after it (None = all pending, including rows without scraped_at).
        """
        query = f"SELECT COUNT(*) FROM ({self._PENDING_JOBS_SQL} AND {self._AGGREGATOR_CLAUSE}"
        params = []
        if since is not None:
            # First seen at or after `since`: no earlier (or undated) hit
            query += (" AND NOT EXISTS (SELECT 1 FROM job_searches js"
                      " WHERE js.linkedin_job_id = uj.linkedin_job_id"
                      " AND (js.scraped_at IS NULL OR js.scraped_at < ?))")
            params.append(since)
        query += ")"
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        count = conn.execute(query, params).fetchone()[0]
        conn.close()
        return count

    def save_job_analysis(self, match_result):
        """Save or update job post analysis results."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()

        matched_keywords_str = ','.join(match_result.matched_keywords)

        cursor.execute("""
            INSERT OR REPLACE INTO job_posts (
                linkedin_job_id, description, applicant_count, date_time,
                total_matches, weighted_score, matched_keywords, match_percentage,
                employment_type, job_function, seniority_level, industries,
                applicant_count_qualifier, scraped_at, apply_type, apply_url,
                scoring_version, posted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            match_result.linkedin_job_id,
            match_result.description,
            match_result.applicant_count,
            match_result.date_time,
            match_result.total_matches,
            match_result.weighted_score,
            matched_keywords_str,
            match_result.match_percentage,
            match_result.employment_type,
            match_result.job_function,
            match_result.seniority_level,
            match_result.industries,
            match_result.applicant_count_qualifier,
            match_result.scraped_at,
            match_result.apply_type,
            match_result.apply_url,
            match_result.scoring_version,
            match_result.posted_at,
        ))
        # Same transaction: the list never shows a job without its new analysis
        summary_cache.refresh_jobs(cursor, [match_result.linkedin_job_id])

        conn.commit()
        conn.close()

    def get_analyzed_jobs(self, min_score=0, min_keywords=0,
                          order_by='weighted_score DESC', limit=None):
        """Get analyzed jobs with optional filtering."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        query = """
            SELECT
                jp.linkedin_job_id, js.title, js.company, js.location,
                jp.description, jp.applicant_count, jp.date_time,
                jp.employment_type, jp.job_function, jp.seniority_level,
                jp.industries, jp.total_matches, jp.weighted_score,
                jp.matched_keywords, jp.match_percentage, js.source, js.job_url
            FROM job_posts jp
            INNER JOIN job_searches js ON js.linkedin_job_id = jp.linkedin_job_id
            WHERE jp.weighted_score >= ?
            GROUP BY jp.linkedin_job_id
        """
        params = [min_score]

        if min_keywords > 0:
            query += " HAVING (LENGTH(jp.matched_keywords) - LENGTH(REPLACE(jp.matched_keywords, ',', '')) + 1) >= ?"
            params.append(min_keywords)

        query += f" ORDER BY {order_by}"

        if limit:
            query += f" LIMIT {limit}"

        cursor.execute(query, params)
        rows = cursor.fetchall()
        conn.close()

        results = []
        for row in rows:
            result = dict(row)
            if result.get('matched_keywords'):
                result['matched_keywords'] = result['matched_keywords'].split(',')
            results.append(result)

        return results

    def get_analysis_stats(self):
        """Get statistics about analyzed jobs."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT
                COUNT(*) as total_analyzed,
                AVG(weighted_score) as avg_score,
                MAX(weighted_score) as max_score,
                AVG(match_percentage) as avg_match_pct
            FROM job_posts
        """)

        row = cursor.fetchone()
        conn.close()

        return {
            'total_analyzed': row[0],
            'avg_score': row[1] or 0,
            'max_score': row[2] or 0,
            'avg_match_pct': row[3] or 0
        }

    # Whitelist of sortable columns: user input only ever selects a key here
    SORT_COLUMNS = {
        'linkedin_job_id': 'linkedin_job_id',
        'title': 'title',
        'company': 'company',
        'location': 'location',
        'date_time': 'date_time',
        'applicant_count': 'applicant_count',
        'total_matches': 'total_matches',
        'weighted_score': 'weighted_score',
        'match_percentage': 'match_percentage',
    }
    SORT_DIRECTIONS = {'asc': 'ASC', 'desc': 'DESC'}
    DEFAULT_SORT = 'date_time'
    DEFAULT_DIRECTION = 'desc'
    # Application type filter values; 'unknown' matches NULL
    APPLY_FILTERS = ('easy_apply', 'external', 'unknown')
    # Applied filter values: 'hide' / 'only' also match postings with the
    # same (title, company) as an applied job, since job_summary_unique
    # keeps up to 2 postings per pair
    APPLIED_FILTERS = ('hide', 'only', 'all')
    # Source filter values (utils/job_keys.py); 'linkedin' matches NULL
    SOURCE_FILTERS = SOURCES
    # seniority_level values hidden by hide_above_level (from config.settings)
    ABOVE_TARGET_LEVELS = levels_above(TARGET_SENIORITY_LEVELS)
    # Review outcomes of a scheduled run (job_reviews.status). The retry
    # statuses stay visible to hide_reviewed: the job still needs work.
    REVIEW_STATUSES = ('ready', 'partial', 'skipped', 'blocked', 'unprocessed')
    REVIEW_RETRY_STATUSES = ('partial', 'unprocessed')
    # How a scheduled run can end (schedule_runs.status, besides 'running')
    RUN_END_STATUSES = ('completed', 'interrupted', 'failed')

    # Row of the summary view `v` is an applied job or a (title, company) twin
    # of one. IFNULL: rows with a NULL title/company count as not applied.
    _APPLIED_SQL = (
        "(v.linkedin_job_id IN (SELECT linkedin_job_id FROM applications)"
        " OR IFNULL((v.title, v.company) IN ("
        "SELECT s.title, s.company FROM applications a"
        " CROSS JOIN job_searches s ON s.linkedin_job_id = a.linkedin_job_id), 0))"
    )
    # "Under 25 applicants": 'under' qualifier, or a historical 25 with no
    # qualifier (the old parser stored "Be among the first 25" that way)
    _UNDER_25_SQL = (
        "(applicant_count < 25 OR (applicant_count = 25 AND"
        " (applicant_count_qualifier IS NULL OR applicant_count_qualifier = 'under')))"
    )

    @staticmethod
    def _like_pattern(text):
        """%text% for LIKE ... ESCAPE '\\', with wildcards in text escaped."""
        escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def _build_summary_filters(self, min_score=0, days=7, location=None,
                               hours=None, hide_blacklisted=False,
                               apply_type=None, hide_aggregators=False,
                               hide_above_level=False, search=None,
                               employment_types=None, max_score=None,
                               min_match=None, keywords=None, under_25=False,
                               applied='all', source=None, hide_reviewed=False,
                               use_cache=False):
        """Build the WHERE clause and bound params shared by summary queries.

        The view (or job_summary_cache, with use_cache) must be aliased `v`.
        List filters (employment_types, keywords) match any of their values;
        an empty list is no filter.
        hide_reviewed hides jobs a scheduled run already finished with
        (job_reviews status not in REVIEW_RETRY_STATUSES).
        """
        # The cache holds every row of the group; the unique list shows the
        # first MAX_PER_GROUP (what job_summary_unique does)
        clauses = [f"group_rank <= {summary_cache.MAX_PER_GROUP}"] if use_cache else []
        clauses.append("weighted_score >= ?")
        params = [min_score]

        if max_score is not None:
            clauses.append("weighted_score <= ?")
            params.append(max_score)

        if min_match is not None:
            clauses.append("match_percentage >= ?")
            params.append(min_match)

        if days is not None:
            clauses.append("date_time >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)")
            params.append(f"-{int(days)} days")

        if hours is not None:
            clauses.append("date_time >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)")
            params.append(f"-{int(hours)} hours")

        if location:
            clauses.append("LOWER(location) LIKE LOWER(?)")
            params.append(f"%{location}%")

        if search:
            clauses.append("(LOWER(title) LIKE LOWER(?) ESCAPE '\\'"
                           " OR LOWER(company) LIKE LOWER(?) ESCAPE '\\')")
            pattern = self._like_pattern(search)
            params.extend([pattern, pattern])

        if employment_types:
            placeholders = ", ".join("?" * len(employment_types))
            clauses.append(f"employment_type IN ({placeholders})")
            params.extend(employment_types)

        if keywords:
            # matched_keywords is comma-separated: the commas around each
            # value keep "Java" from matching "JavaScript"
            clauses.append("(" + " OR ".join(
                ["instr(',' || matched_keywords || ',', ?) > 0"] * len(keywords)) + ")")
            params.extend(f",{kw}," for kw in keywords)

        if under_25:
            clauses.append(self._UNDER_25_SQL)

        if hide_blacklisted:
            clauses.append(
                "(company IS NULL OR company NOT IN "
                "(SELECT company FROM blacklisted_companies))"
            )

        if apply_type == 'unknown':
            clauses.append("apply_type IS NULL")
        elif apply_type in self.APPLY_FILTERS:
            clauses.append("apply_type = ?")
            params.append(apply_type)

        if source == LINKEDIN:
            clauses.append("source IS NULL")
        elif source in self.SOURCE_FILTERS:
            clauses.append("source = ?")
            params.append(source)

        if hide_aggregators:
            clauses.append(
                "(company IS NULL OR company NOT IN "
                "(SELECT company FROM aggregator_companies))"
            )

        # NULL and unranked values ("Not Applicable") are always kept by the
        # seniority check; the title check (see _connect_summary) still applies
        if hide_above_level:
            if self.ABOVE_TARGET_LEVELS:
                placeholders = ", ".join("?" * len(self.ABOVE_TARGET_LEVELS))
                clauses.append(
                    f"(seniority_level IS NULL OR seniority_level NOT IN ({placeholders}))")
                params.extend(self.ABOVE_TARGET_LEVELS)
            clauses.append("title_above = 0" if use_cache else "NOT title_above_level(title)")

        if applied == 'hide':
            clauses.append(f"NOT {self._APPLIED_SQL}")
        elif applied == 'only':
            clauses.append(self._APPLIED_SQL)

        if hide_reviewed:
            placeholders = ", ".join("?" * len(self.REVIEW_RETRY_STATUSES))
            clauses.append(
                "v.linkedin_job_id NOT IN (SELECT linkedin_job_id FROM job_reviews"
                f" WHERE status NOT IN ({placeholders}))")
            params.extend(self.REVIEW_RETRY_STATUSES)

        return " WHERE " + " AND ".join(clauses), params

    @staticmethod
    def ping(db_file):
        """Cheap read-only check for health probes: the database opens and its
        main table is readable. Returns the schema version (0 if unversioned).
        Doesn't migrate or take a write lock (unlike SQLiteStorage() on an
        unversioned database). Raises sqlite3.Error."""
        uri = Path(db_file).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            conn.execute("SELECT 1 FROM job_posts LIMIT 1").fetchall()
            return db_migrations.applied_version(conn)
        finally:
            conn.close()

    def _connect_summary(self):
        """Connection for summary queries, with the SQL functions they use."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.create_function("title_above_level", 1,
                             lambda title: int(title_above_level(title)),
                             deterministic=True)
        return conn

    def _summary_source(self, conn, unique, cache=None):
        """(relation, columns, use_cache) a summary query reads from.

        The unique list reads job_summary_cache. It falls back to the view
        while the cache has no rows although there are jobs (just after the
        migration that created it, before the first rebuild), or if the table
        is missing; `cache=False` forces the view (tests compare the two).
        """
        if not unique:
            return "job_summary", "*", False
        if cache is not False:
            try:
                has_rows = conn.execute(
                    f"SELECT EXISTS(SELECT 1 FROM {summary_cache.TABLE})").fetchone()[0]
                if has_rows or cache or not self.SUMMARY_VIEW_FALLBACK or not conn.execute(
                        "SELECT EXISTS(SELECT 1 FROM job_posts)").fetchone()[0]:
                    return summary_cache.TABLE, ", ".join(summary_cache.COLUMNS), True
            except sqlite3.OperationalError:  # No such table
                pass
        return "job_summary_unique", "*", False

    def get_job_summary(self, limit=None, unique=False, page=1, per_page=50,
                        sort=DEFAULT_SORT, direction=DEFAULT_DIRECTION,
                        cache=None, **filters):
        """Get one page of the job summary (unique=True: at most 2 rows per
        title and company, read from job_summary_cache).

        filters: keyword arguments of _build_summary_filters (days defaults
        to 7). per_page=None disables pagination (all matching rows, or
        `limit`). Invalid sort/direction values fall back to date_time DESC.
        """
        conn = self._connect_summary()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        relation, columns, use_cache = self._summary_source(conn, unique, cache)
        where, params = self._build_summary_filters(use_cache=use_cache, **filters)

        if sort not in self.SORT_COLUMNS or direction not in self.SORT_DIRECTIONS:
            sort, direction = self.DEFAULT_SORT, self.DEFAULT_DIRECTION
        col = self.SORT_COLUMNS[sort]
        dir_sql = self.SORT_DIRECTIONS[direction]

        # NULLs always last; linkedin_job_id as tiebreaker keeps pages stable
        query = (f"SELECT {columns} FROM {relation} v{where}"
                 f" ORDER BY {col} IS NULL, {col} {dir_sql},"
                 f" linkedin_job_id {dir_sql}")

        if per_page is not None:
            page = max(1, int(page))
            query += " LIMIT ? OFFSET ?"
            params.extend([int(per_page), (page - 1) * int(per_page)])
        elif limit:
            query += " LIMIT ?"
            params.append(int(limit))

        cursor.execute(query, params)
        rows = cursor.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    def count_job_summary(self, unique=False, cache=None, **filters):
        """Count rows of the job summary matching the given filters."""
        conn = self._connect_summary()
        cursor = conn.cursor()

        relation, _, use_cache = self._summary_source(conn, unique, cache)
        where, params = self._build_summary_filters(use_cache=use_cache, **filters)

        cursor.execute(f"SELECT COUNT(*) FROM {relation} v{where}", params)
        total = cursor.fetchone()[0]
        conn.close()
        return total

    def refresh_job_summary(self, job_ids=None):
        """Bring job_summary_cache up to date: the rows of `job_ids`, or all of
        it (a rebuild, ~1 s on 100k jobs) when None. Call it after anything
        that writes job_posts (or changes a job's title / company) outside
        save_job_analysis, which does it itself."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT, isolation_level=None)
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            if job_ids is None:
                summary_cache.rebuild(cursor)
            else:
                summary_cache.refresh_jobs(cursor, job_ids)
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_employment_types(self):
        """Distinct non-empty job_posts.employment_type values, sorted."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        rows = conn.execute(
            "SELECT DISTINCT employment_type FROM job_posts"
            " WHERE employment_type IS NOT NULL AND employment_type != ''"
            " ORDER BY employment_type").fetchall()
        conn.close()
        return [r[0] for r in rows]

    def get_description_snippets(self, job_ids, length=500):
        """{linkedin_job_id: first `length` chars of the description} for
        the given IDs (one page of results, kept out of the views)."""
        if not job_ids:
            return {}
        placeholders = ", ".join("?" * len(job_ids))
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        rows = conn.execute(
            f"SELECT linkedin_job_id, SUBSTR(description, 1, ?) FROM job_posts"
            f" WHERE linkedin_job_id IN ({placeholders})",
            [int(length)] + list(job_ids)).fetchall()
        conn.close()
        return {r[0]: r[1] for r in rows if r[1]}

    def export_job_summary_csv(self, filepath=None, min_score=0, unique=True):
        """Export job summary to CSV file."""
        import csv

        if filepath is None:
            filename = 'job_summary_unique.csv' if unique else 'job_summary.csv'
            filepath = self.db_file.parent.parent / filename

        jobs = self.get_job_summary(min_score=min_score, unique=unique,
                                    per_page=None)

        if not jobs:
            print("No jobs to export")
            return None

        columns = [
            'linkedin_job_id', 'title', 'company', 'location',
            'date_time', 'applicant_count', 'weighted_score',
            'match_percentage', 'total_matches', 'matched_keywords',
            'apply_type', 'apply_url', 'seniority_level', 'source', 'job_url'
        ]

        with open(filepath, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction='ignore')
            writer.writeheader()
            for job in jobs:
                writer.writerow(job)

        print(f"✅ Exported {len(jobs)} jobs to {filepath}")
        return filepath

    def add_blacklisted_company(self, company):
        """Add a company to the blacklist (idempotent)."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO blacklisted_companies (company) VALUES (?)",
            (company,)
        )
        conn.commit()
        conn.close()

    def remove_blacklisted_company(self, company):
        """Remove a company from the blacklist."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM blacklisted_companies WHERE company = ?",
            (company,)
        )
        conn.commit()
        conn.close()

    def get_blacklisted_companies(self):
        """Return a sorted list of blacklisted company names."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT company FROM blacklisted_companies ORDER BY company ASC"
        )
        rows = cursor.fetchall()
        conn.close()
        return [r[0] for r in rows]

    def job_post_exists(self, linkedin_job_id):
        """True if job_posts has a row for this ID."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        row = conn.execute("SELECT 1 FROM job_posts WHERE linkedin_job_id = ?",
                           (linkedin_job_id,)).fetchone()
        conn.close()
        return row is not None

    def save_application(self, linkedin_job_id, applied_on, notes=None):
        """Mark a job as applied, or update its date/notes (upsert).

        applied_on: 'YYYY-MM-DD' (a local date picked by the user).
        """
        now = utc_now_iso()
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.execute("""
            INSERT INTO applications
                (linkedin_job_id, applied_on, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(linkedin_job_id) DO UPDATE SET
                applied_on = excluded.applied_on,
                notes = excluded.notes,
                updated_at = excluded.updated_at
        """, (linkedin_job_id, applied_on, notes, now, now))
        conn.commit()
        conn.close()

    def remove_application(self, linkedin_job_id):
        """Unmark a job as applied."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.execute("DELETE FROM applications WHERE linkedin_job_id = ?",
                     (linkedin_job_id,))
        conn.commit()
        conn.close()

    def get_applications(self):
        """All applications, most recently applied first."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT linkedin_job_id, applied_on, notes, created_at, updated_at"
            " FROM applications ORDER BY applied_on DESC, linkedin_job_id").fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_application_status(self, jobs):
        """Application info for one page of summary rows.

        Returns {linkedin_job_id: {'applied_on', 'notes', 'similar'}}, only for
        jobs that are applied (similar=False) or share (title, company) with
        an applied job (similar=True, applied_on of that job).
        """
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        own = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT linkedin_job_id, applied_on, notes FROM applications")}
        pairs = {}
        for title, company, applied_on in conn.execute(
                "SELECT s.title, s.company, a.applied_on FROM applications a"
                " JOIN job_searches s ON s.linkedin_job_id = a.linkedin_job_id"):
            if title is not None and company is not None:
                pairs[(title, company)] = max(applied_on, pairs.get((title, company), ''))
        conn.close()

        status = {}
        for job in jobs:
            job_id = job['linkedin_job_id']
            if job_id in own:
                applied_on, notes = own[job_id]
                status[job_id] = {'applied_on': applied_on, 'notes': notes, 'similar': False}
            elif (job.get('title'), job.get('company')) in pairs:
                status[job_id] = {'applied_on': pairs[(job['title'], job['company'])],
                                  'notes': None, 'similar': True}
        return status

    # ------------------------------------------------------------------
    # Scheduled application runs: run log + per-job review outcomes
    # ------------------------------------------------------------------

    def start_schedule_run(self, name, window_from=None):
        """Open a run and return its row (dict).

        window_from defaults to started_at of the last *completed* run with
        the same name (NULL on the first one): the checkpoint. It is the
        start of that run, not its end, because that run only saw the jobs
        that existed when it began. Interrupted or failed runs don't advance
        the checkpoint (their per-job reviews still do their part). Any run
        of the same name still 'running' is closed as 'interrupted': runs
        are sequential, so it must have died.
        """
        now = utc_now_iso()
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        try:
            conn.execute(
                "UPDATE schedule_runs SET status = 'interrupted', finished_at = ?"
                " WHERE name = ? AND status = 'running'", (now, name))
            if window_from is None:
                row = conn.execute(
                    "SELECT MAX(started_at) FROM schedule_runs"
                    " WHERE name = ? AND status = 'completed'", (name,)).fetchone()
                window_from = row[0]
            cursor = conn.execute(
                "INSERT INTO schedule_runs (name, started_at, window_from, status)"
                " VALUES (?, ?, ?, 'running')", (name, now, window_from))
            run_id = cursor.lastrowid
            conn.commit()
        finally:
            conn.close()
        return self.get_schedule_run(run_id)

    def finish_schedule_run(self, run_id, status, summary=None):
        """Close a run with 'completed' / 'interrupted' / 'failed'.

        Returns the updated row, or None if the run doesn't exist.
        """
        if status not in self.RUN_END_STATUSES:
            raise ValueError("invalid run status: %r" % (status,))
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        try:
            cursor = conn.execute(
                "UPDATE schedule_runs SET status = ?, finished_at = ?, summary = ?"
                " WHERE id = ?", (status, utc_now_iso(), summary, run_id))
            conn.commit()
            if cursor.rowcount == 0:
                return None
        finally:
            conn.close()
        return self.get_schedule_run(run_id)

    def get_schedule_run(self, run_id):
        """One run as a dict with its review counts, or None."""
        runs = self._schedule_runs("WHERE id = ?", (run_id,))
        return runs[0] if runs else None

    def list_schedule_runs(self, name=None, limit=20):
        """Runs, newest first, each with `counts` = {review status: jobs}."""
        if name:
            return self._schedule_runs("WHERE name = ?", (name,), limit)
        return self._schedule_runs("", (), limit)

    def _schedule_runs(self, where, params, limit=None):
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        try:
            query = ("SELECT id, name, started_at, window_from, finished_at, status,"
                     " summary FROM schedule_runs " + where +
                     " ORDER BY started_at DESC, id DESC")
            query_params = list(params)
            if limit is not None:
                query += " LIMIT ?"
                query_params.append(int(limit))
            runs = [dict(r) for r in conn.execute(query, query_params)]
            counts = {}
            if runs:
                placeholders = ", ".join("?" * len(runs))
                for run_id, status, n in conn.execute(
                        "SELECT run_id, status, COUNT(*) FROM job_reviews"
                        f" WHERE run_id IN ({placeholders}) GROUP BY run_id, status",
                        [r['id'] for r in runs]):
                    counts.setdefault(run_id, {})[status] = n
        finally:
            conn.close()
        for run in runs:
            run['counts'] = counts.get(run['id'], {})
        return runs

    def schedule_run_exists(self, run_id):
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        row = conn.execute("SELECT 1 FROM schedule_runs WHERE id = ?",
                           (run_id,)).fetchone()
        conn.close()
        return row is not None

    def save_job_review(self, linkedin_job_id, status, reason=None, run_id=None):
        """Record the outcome of reviewing a job (upsert, latest wins).

        reviewed_at is when the job was first reviewed; updated_at changes on
        every save.
        """
        if status not in self.REVIEW_STATUSES:
            raise ValueError("invalid review status: %r" % (status,))
        now = utc_now_iso()
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        try:
            conn.execute("""
                INSERT INTO job_reviews
                    (linkedin_job_id, status, reason, run_id, reviewed_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(linkedin_job_id) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    run_id = excluded.run_id,
                    updated_at = excluded.updated_at
            """, (linkedin_job_id, status, reason, run_id, now, now))
            conn.commit()
        finally:
            conn.close()

    def remove_job_review(self, linkedin_job_id):
        """Forget a job's review so it can show up in the shortlist again."""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.execute("DELETE FROM job_reviews WHERE linkedin_job_id = ?",
                     (linkedin_job_id,))
        conn.commit()
        conn.close()

    def get_job_reviews(self, run_id=None, status=None, limit=100):
        """Reviews, most recently updated first."""
        clauses, params = [], []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        conn = sqlite3.connect(self.db_file, timeout=BUSY_TIMEOUT)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT linkedin_job_id, status, reason, run_id, reviewed_at, updated_at"
            f" FROM job_reviews{where} ORDER BY updated_at DESC, linkedin_job_id"
            " LIMIT ?", params + [int(limit)]).fetchall()
        conn.close()
        return [dict(r) for r in rows]
