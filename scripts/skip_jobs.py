"""Take jobs out of the analysis queue (their detail page is never fetched), or put them back.

The jobs are listed in a tab-separated file, one per line:
    <linkedin_job_id> TAB <title> TAB <company> TAB <reason>
Only the first column is required (a plain list of IDs works; give `--reason`). Blank lines
and lines starting with `#` are ignored. Invalid IDs and jobs that already have a
`job_posts` row are skipped over and counted. Reversible: `--undo` puts the listed jobs back.

Usage:
    python -m scripts.skip_jobs FILE [--reason TEXT] [--dry-run] [--undo] [--db PATH]
    python -m scripts.skip_jobs --list [--limit N] [--like 'title filter%']   # read-only review

`--list` prints the skipped jobs (newest first): reason, title, company. It is how the title
filter's decisions are reviewed.

A job's `job_searches` rows stay; it simply has no `job_posts` row and is no longer in the
queue, so it doesn't show in the web UI (like aggregator jobs). Quick write, no lock needed
(WAL, 60 s busy timeout). Exit code: 0 done, 1 on errors (nothing is changed then).
"""
import argparse
import logging
import re
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.env import DB_PATH  # noqa: E402
from utils.db_migrations import SchemaOutdated  # noqa: E402
from utils.sqlite_storage import SQLiteStorage  # noqa: E402

logger = logging.getLogger(__name__)
VALID_ID = re.compile(r"\d{10}")


def read_jobs(path):
    """(valid jobs, invalid lines) from the file; each job is (id, title, company, reason)."""
    jobs, invalid = [], []
    seen = set()
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cells = [c.strip() for c in line.split("\t")] + ["", "", ""]
        job_id, title, company, reason = cells[:4]
        if not VALID_ID.fullmatch(job_id):
            invalid.append((number, line[:60]))
        elif job_id not in seen:
            seen.add(job_id)
            jobs.append((job_id, title or None, company or None, reason or None))
    return jobs, invalid


def run(path, db_file, reason=None, dry_run=False, undo=False):
    """Apply the file; returns (changed, listed, invalid)."""
    jobs, invalid = read_jobs(path)
    if not undo and not reason and any(not j[3] for j in jobs):
        raise ValueError("some lines have no reason: pass --reason")
    if dry_run:
        conn = sqlite3.connect(Path(db_file).resolve().as_uri() + "?mode=ro", uri=True,
                               timeout=60)
        try:
            marked = {r[0] for r in conn.execute(
                "SELECT linkedin_job_id FROM skipped_jobs")}
            done = {r[0] for r in conn.execute("SELECT linkedin_job_id FROM job_posts")}
        finally:
            conn.close()
        ids = [j[0] for j in jobs]
        changed = (sum(1 for i in ids if i in marked) if undo
                   else sum(1 for i in ids if i not in marked and i not in done))
        return changed, len(jobs), invalid
    storage = SQLiteStorage(db_file=str(db_file))  # refuses a database behind the code
    if undo:
        changed = storage.unskip_jobs([j[0] for j in jobs])
    else:
        changed = storage.skip_jobs(jobs, reason)
    return changed, len(jobs), invalid


def list_skipped(db_file, limit, like):
    """Rows of skipped_jobs (newest first), read-only."""
    conn = sqlite3.connect(Path(db_file).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        total = conn.execute("SELECT COUNT(*) FROM skipped_jobs WHERE reason LIKE ?",
                             (like,)).fetchone()[0]
        rows = conn.execute(
            "SELECT reason, title, company, skipped_at FROM skipped_jobs WHERE reason LIKE ?"
            " ORDER BY skipped_at DESC, rowid DESC LIMIT ?", (like, limit)).fetchall()
    finally:
        conn.close()
    return total, rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("file", nargs="?", help="tab-separated file of jobs")
    parser.add_argument("--list", action="store_true", help="list the skipped jobs (read-only)")
    parser.add_argument("--limit", type=int, default=200, help="rows for --list (default 200)")
    parser.add_argument("--like", default="%", help="reason filter for --list (SQL LIKE)")
    parser.add_argument("--reason", help="reason for lines that have none")
    parser.add_argument("--dry-run", action="store_true", help="count only, change nothing")
    parser.add_argument("--undo", action="store_true", help="put the listed jobs back")
    parser.add_argument("--db", default=str(DB_PATH), help="database file")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.list:
        try:
            total, rows = list_skipped(args.db, args.limit, args.like)
        except sqlite3.Error as e:
            logger.error("Could not read skipped_jobs: %s", e)
            return 1
        print("%d skipped jobs match; showing %d" % (total, len(rows)))
        for reason, title, company, at in rows:
            print("%s | %s | %s | %s" % (at, reason, title, company))
        return 0
    if not args.file:
        parser.error("a FILE is required (or --list)")
    try:
        changed, listed, invalid = run(args.file, args.db, args.reason, args.dry_run, args.undo)
    except (OSError, ValueError, sqlite3.Error, SchemaOutdated) as e:
        logger.error("Nothing changed: %s", e)
        return 1
    verb = "put back" if args.undo else "skipped"
    logger.info("%s%d of %d listed jobs %s (the rest were already %s or already analyzed);"
                " %d invalid lines",
                "[dry run] would be " if args.dry_run else "", changed, listed, verb,
                "in the queue" if args.undo else "skipped", len(invalid))
    for number, text in invalid[:10]:
        logger.warning("line %d is not a 10-digit job id: %r", number, text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
