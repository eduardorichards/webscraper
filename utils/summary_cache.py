"""job_summary_cache: the rows the job list shows, precomputed.

The views `job_summary` / `job_summary_unique` join job_posts and
job_searches, group, number the rows per (title, company) and only then apply
the list's filters, so every page load pays for the whole history (twice: the
count and the page). This table holds the same rows once, with the rank per
(title, company) stored, and indexes on what the list filters and sorts by.
`SQLiteStorage.get_job_summary(unique=True)` and `count_job_summary(unique=True)`
read it. The views stay (unique=False, and the previous release still uses them).

It is derived data: `rebuild()` recreates all of it from job_posts and
job_searches, and does so on every `SQLiteStorage.migrate()` (each deploy).
Between rebuilds it is kept up to date by `refresh_jobs()`, called by every
writer of job_posts: `save_job_analysis` (the analysis of LinkedIn and ATS jobs),
`scripts/rescore_jobs.py` and `scripts/backfill_apply_type.py`, and a full
rebuild at the end of each scraper run. Anything new that writes job_posts (or
changes the title / company of a job) must call `SQLiteStorage.refresh_job_summary`.

Rules the rows follow:
- one row per job in job_posts that has a job_searches row, with the columns of
  its first hit (lowest job_searches.id). The views take them from "an arbitrary
  row" of the job's hits (bare columns of a GROUP BY); in practice SQLite gives
  the first one, which is what the list has always shown (checked on a copy of
  the production data: the 1,516 jobs whose hits disagree on title, company or
  location all matched the first hit). A job's title can change between hits,
  so the latest hit might be a better choice, but that is a change of what the
  list shows, not of how fast it is;
- `group_rank`: position within the same (title, company), lowest
  applicant_count first, NULL last, ties by linkedin_job_id; the unique list
  shows ranks 1..MAX_PER_GROUP;
- `title_above`: title_above_level(title), stored so the list's filter doesn't
  call Python for every row.
"""
from utils.seniority import title_above_level

TABLE = "job_summary_cache"
# The columns of the views, in order: what the list and the API return
COLUMNS = (
    "linkedin_job_id", "title", "company", "location", "date_time",
    "applicant_count", "weighted_score", "match_percentage", "total_matches",
    "matched_keywords", "apply_type", "apply_url", "seniority_level",
    "applicant_count_qualifier", "employment_type", "industries", "source",
    "job_url",
)
MAX_PER_GROUP = 2
CHUNK = 500  # Job IDs per statement, under SQLite's variable limit

_SOURCE_SQL = """
    SELECT jp.linkedin_job_id, js.title, js.company, js.location,
           COALESCE(jp.posted_at, jp.date_time) AS date_time,
           jp.applicant_count, jp.weighted_score, jp.match_percentage,
           jp.total_matches, jp.matched_keywords, jp.apply_type, jp.apply_url,
           jp.seniority_level, jp.applicant_count_qualifier, jp.employment_type,
           jp.industries, js.source, js.job_url
    FROM job_posts jp
    JOIN job_searches js ON js.id = (
        SELECT MIN(id) FROM job_searches WHERE linkedin_job_id = jp.linkedin_job_id)
"""
_RANK_ORDER = "applicant_count IS NULL, applicant_count ASC, linkedin_job_id"
_COLUMN_LIST = ", ".join(COLUMNS)


def _register_functions(cursor):
    cursor.connection.create_function(
        "title_above_level", 1, lambda title: int(title_above_level(title)),
        deterministic=True)


def rebuild(cursor):
    """Recreate every row from job_posts and job_searches (one statement
    ranks all groups). The caller owns the transaction."""
    _register_functions(cursor)
    cursor.execute(f"DELETE FROM {TABLE}")
    cursor.execute(f"""
        INSERT INTO {TABLE} ({_COLUMN_LIST}, group_rank, title_above)
        SELECT {_COLUMN_LIST},
               ROW_NUMBER() OVER (PARTITION BY title, company ORDER BY {_RANK_ORDER}),
               title_above_level(title)
        FROM ({_SOURCE_SQL})
    """)


def _group_clause(title, company):
    """WHERE for one (title, company) group; NULLs match NULLs, and a plain
    `=` otherwise so the group index is used."""
    clauses, params = [], []
    for column, value in (("title", title), ("company", company)):
        if value is None:
            clauses.append(f"{column} IS NULL")
        else:
            clauses.append(f"{column} = ?")
            params.append(value)
    return " AND ".join(clauses), params


def _rerank(cursor, title, company):
    where, params = _group_clause(title, company)
    ids = [row[0] for row in cursor.execute(
        f"SELECT linkedin_job_id FROM {TABLE} WHERE {where} ORDER BY {_RANK_ORDER}", params)]
    cursor.executemany(
        f"UPDATE {TABLE} SET group_rank = ? WHERE linkedin_job_id = ? AND group_rank != ?",
        [(rank, job_id, rank) for rank, job_id in enumerate(ids, 1)])


def refresh_jobs(cursor, job_ids):
    """Bring the rows of these jobs up to date (inserting, updating, or
    removing them) and re-rank the groups they leave and join. The caller owns
    the transaction."""
    ids = list(dict.fromkeys(job_ids))
    if not ids:
        return
    groups = set()
    placeholders = ", ".join("?" * len(COLUMNS))
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start:start + CHUNK]
        marks = ", ".join("?" * len(chunk))
        groups.update(cursor.execute(
            f"SELECT title, company FROM {TABLE} WHERE linkedin_job_id IN ({marks})", chunk))
        cursor.execute(f"DELETE FROM {TABLE} WHERE linkedin_job_id IN ({marks})", chunk)
        rows = cursor.execute(
            f"{_SOURCE_SQL} WHERE jp.linkedin_job_id IN ({marks})", chunk).fetchall()
        # group_rank is a placeholder until the groups are re-ranked below
        cursor.executemany(
            f"INSERT INTO {TABLE} ({_COLUMN_LIST}, group_rank, title_above)"
            f" VALUES ({placeholders}, 1, ?)",
            [tuple(row) + (int(title_above_level(row[1])),) for row in rows])
        groups.update((row[1], row[2]) for row in rows)
    for title, company in groups:
        _rerank(cursor, title, company)
