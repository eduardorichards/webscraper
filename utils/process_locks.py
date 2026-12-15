"""Lock files written as `<pid> ...` (run_scraper.sh's locks and deploy.pending)."""
import os
from pathlib import Path


def pid_alive(pid):
    if pid <= 0:  # os.kill(0, ...) would target our own process group
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # Exists, owned by another user
        return True
    return True


def live_pid(path):
    """PID named by the lock file if that process is running, else None (no file, an
    unreadable one or a stale PID)."""
    try:
        pid = int(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return pid if pid_alive(pid) else None
