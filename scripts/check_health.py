"""Outage alert: tell me on Telegram when no LinkedIn search has finished for a while.

Meant for cron (every 30 minutes). It reads `search_runs` read-only and looks at the
newest run with status 'ok' (ATS runs, `ats:...`, are left out: they are daily). If it
finished more than HEALTH_MAX_HOURS ago (default 3), it sends one alert, and a reminder
every HEALTH_REMIND_HOURS (default 24) while the outage lasts; when a search finishes
again it sends a "recovered" message. The state is a small file next to the locks.

It stays quiet while a deploy is pending (the scheduled runs skip on purpose) and when
there is no history yet. The Telegram settings are the ones of `deploy.sh`
(`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.deploy-notify`); the token is never
printed or logged.

Usage:
    python -m scripts.check_health [--db PATH] [--dry-run]

Exit code: 0 when the check ran (healthy or not), 1 when it could not run.
"""

import argparse
import logging
import os
import sqlite3
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.env import DB_PATH, HEALTH_MAX_HOURS, HEALTH_REMIND_HOURS, LOG_DIR  # noqa: E402
from scripts.backfill_apply_type import deploy_pending_pid  # noqa: E402

logger = logging.getLogger(__name__)

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TELEGRAM_URL = "https://api.telegram.org"
STATE_NAME = "health.state"

LAST_OK_QUERY = ("SELECT MAX(finished_at) FROM search_runs "
                 "WHERE status = 'ok' AND finished_at IS NOT NULL "
                 "AND template_name NOT LIKE 'ats:%'")


def parse_utc(value):
    return datetime.strptime(value, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)


def last_ok_search(db_file):
    """`finished_at` of the newest ok LinkedIn search run, or None. Read-only."""
    if not Path(db_file).exists():
        return None
    uri = Path(db_file).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        return conn.execute(LAST_OK_QUERY).fetchone()[0]
    except sqlite3.OperationalError:  # No search_runs table yet
        return None
    finally:
        conn.close()


def notify_file():
    """`.deploy-notify`: NOTIFY_FILE, else next to the app (in the release layout it
    sits two levels above the release: BASE/releases/<hash>/)."""
    explicit = os.environ.get("NOTIFY_FILE", "").strip()
    if explicit:
        return Path(explicit)
    for candidate in (PROJECT_ROOT / ".deploy-notify",
                      PROJECT_ROOT.parent.parent / ".deploy-notify"):
        if candidate.is_file():
            return candidate
    return PROJECT_ROOT / ".deploy-notify"


def read_telegram_settings(path):
    """(token, chat_id) from plain KEY=value lines, or None if either is missing."""
    values = {}
    try:
        for line in Path(path).read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
    except OSError:
        return None
    token, chat_id = values.get("TELEGRAM_BOT_TOKEN"), values.get("TELEGRAM_CHAT_ID")
    return (token, chat_id) if token and chat_id else None


def send_telegram(token, chat_id, text, base_url=TELEGRAM_URL):
    """Send a message; returns True on success. Never raises and never leaks the token."""
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    request = urllib.request.Request(f"{base_url}/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(request, timeout=15):
            return True
    except Exception as e:  # urllib errors can carry the URL, which holds the token
        logger.warning("The Telegram message could not be sent: %s",
                       str(e).replace(token, "<token>"))
        return False


def read_state(path):
    """(alerted_at, reminded_at) as datetimes, or None when no outage is open."""
    try:
        alerted, reminded = Path(path).read_text().split()[:2]
        return parse_utc(alerted), parse_utc(reminded)
    except (OSError, ValueError):
        return None


def write_state(path, alerted_at, reminded_at):
    Path(path).write_text(f"{alerted_at.strftime(TIMESTAMP_FORMAT)} "
                          f"{reminded_at.strftime(TIMESTAMP_FORMAT)}\n")


def hours_text(delta):
    return f"{delta.total_seconds() / 3600:.1f} h"


def decide(last_ok, now, state, max_hours, remind_hours):
    """What to do: 'quiet', 'alert', 'remind' or 'recovered'. Pure, for the tests."""
    stale = last_ok is not None and now - last_ok > timedelta(hours=max_hours)
    if stale and state is None:
        return "alert"
    if stale and now - state[1] >= timedelta(hours=remind_hours):
        return "remind"
    if not stale and state is not None:
        return "recovered"
    return "quiet"


def check(db_file, log_dir, now=None, max_hours=HEALTH_MAX_HOURS,
          remind_hours=HEALTH_REMIND_HOURS, send=None, dry_run=False):
    """Run one check; returns the action taken ('quiet', 'alert', 'remind',
    'recovered', 'skipped')."""
    now = now or datetime.now(timezone.utc)
    log_dir = Path(log_dir)
    if deploy_pending_pid(log_dir / "scraper.lock"):
        logger.info("A deploy is pending: scheduled runs skip on purpose, no check")
        return "skipped"

    finished = last_ok_search(db_file)
    last_ok = parse_utc(finished) if finished else None
    state_path = log_dir / STATE_NAME
    state = read_state(state_path)
    action = decide(last_ok, now, state, max_hours, remind_hours)
    if last_ok is None:
        logger.info("No finished search run yet: nothing to check")
        return "quiet"
    age = now - last_ok
    logger.info("Last ok search finished %s ago (limit %s h): %s",
                hours_text(age), max_hours, action)
    if action == "quiet" or dry_run:
        return action

    host = os.uname().nodename.split(".")[0]
    if action == "recovered":
        text = (f"[{host}] ✅ LinkedIn searches are finishing again "
                f"(last ok {hours_text(age)} ago).")
    else:
        prefix = "🚨" if action == "alert" else "⏰ Still down:"
        text = (f"[{host}] {prefix} no LinkedIn search has finished ok for "
                f"{hours_text(age)} (last at {finished}). Check data/logs/cron.log "
                f"and scraper.log.")
    settings = read_telegram_settings(notify_file())
    sent = False
    if settings:
        sent = (send or send_telegram)(settings[0], settings[1], text)
    else:
        logger.warning("Telegram is not configured (%s): alert only logged", notify_file())
    logger.warning("NOTIFY: %s", text)

    # The outage stays open even if the message failed, except that a failed
    # alert is retried on the next run (state is written only after it was sent)
    if action == "recovered":
        if sent or not settings:
            state_path.unlink()
    elif sent or not settings:
        alerted = state[0] if state else now
        write_state(state_path, alerted, now)
    return action


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default=str(DB_PATH), help="database file")
    parser.add_argument("--dry-run", action="store_true",
                        help="only log what it would do; send nothing, change no state")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        check(args.db, LOG_DIR, dry_run=args.dry_run)
    except Exception as e:  # sqlite errors, unreadable state: say so, exit 1
        logger.error("Health check could not run: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
