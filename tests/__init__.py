"""Test utilities"""

from utils.sqlite_storage import SQLiteStorage

# A writer that forgets to refresh job_summary_cache must fail the tests
SQLiteStorage.SUMMARY_VIEW_FALLBACK = False
