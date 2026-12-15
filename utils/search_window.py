"""Catch-up window of the LinkedIn searches.

Every search template looks back a fixed window (`time_posted`, 2 h) and runs hourly, so the
windows overlap by an hour. When runs are skipped or fail (a deploy, a 429 block), that overlap
is not enough and the postings in between are never seen. The window of a template therefore
grows with the time since its last ok run started, up to a cap.
"""
from datetime import datetime, timezone

from config.settings import TIME_POSTED_MAPPING

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MARGIN_SECONDS = 3600     # Overlap kept with the previous run, as in the normal 1 h + 1 h
LOG_THRESHOLD_SECONDS = 600


def base_seconds(time_posted):
    """Seconds of a template's own window (a TIME_POSTED_MAPPING key or a number), or None."""
    if isinstance(time_posted, (int, float)) and not isinstance(time_posted, bool):
        return int(time_posted) if time_posted > 0 else None
    code = TIME_POSTED_MAPPING.get(time_posted)
    return int(code) if code else None


def catchup_window(time_posted, last_started, now, max_hours):
    """(window, extended): `window` is `time_posted` unchanged, or the number of seconds to
    look back; `extended` is True when it is more than 10 minutes wider than the template's.

    last_started: UTC timestamp string of the template's newest ok run (or None).
    max_hours: cap of the window; 0 turns the catch-up off.
    """
    base = base_seconds(time_posted)
    if not max_hours or base is None or not last_started:
        return time_posted, False
    try:
        started = datetime.strptime(last_started, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return time_posted, False
    wanted = (now - started).total_seconds() + MARGIN_SECONDS
    window = int(min(wanted, max_hours * 3600))
    if window <= base:
        return time_posted, False
    return window, window - base > LOG_THRESHOLD_SECONDS
