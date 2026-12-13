#!/bin/bash
# run_scraper.sh - Wrapper for cron execution
# Usage: Add to crontab:
#   0 * * * *    /home/edu/job-scraper/current/run_scraper.sh --phase search   (LinkedIn searches)
#   */15 * * * * /home/edu/job-scraper/current/run_scraper.sh --phase analyze  (detail fetches)
#   45 6 * * *   /home/edu/job-scraper/current/run_scraper.sh --source ats     (ATS boards)
# Without arguments it runs searches and analysis in one go (the old hourly line).
# (`current` is the live release; before the move to release directories the
# path was /home/edu/job-scraper/run_scraper.sh, which still works)
# Arguments are passed to main.py. Runs share scraper.lock, so a LinkedIn run (any
# phase but analyze) and an ATS run never write to the database at the same time:
# whichever starts second skips. `--phase analyze` has its own lock (analysis.lock),
# so a slow analysis never makes a search skip, and two analyses never overlap.

set -euo pipefail

# -P: the real release directory, not the `current` symlink, so a run keeps using
# the release it started with even if `current` is switched meanwhile
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
VENV_DIR="$PROJECT_DIR/venv"

# Load environment config (plain KEY=value lines, see .env.example)
if [ -f "$PROJECT_DIR/.env" ]; then
    set -a
    source "$PROJECT_DIR/.env"
    set +a
fi

# LOG_DIR: relative paths resolve from the project root (same as config/env.py)
LOG_DIR="${LOG_DIR:-data/logs}"
case "$LOG_DIR" in
    /*) ;;
    *) LOG_DIR="$PROJECT_DIR/$LOG_DIR" ;;
esac
LOCK_FILE="$LOG_DIR/scraper.lock"
LOG_FILE="$LOG_DIR/cron.log"

mkdir -p "$LOG_DIR"

# The analysis phase (detail fetches, slow because of the 429 waits) has its own lock
PREV=""
for ARG in "$@"; do
    if [ "$ARG" = "--phase=analyze" ] || { [ "$PREV" = "--phase" ] && [ "$ARG" = "analyze" ]; }; then
        LOCK_FILE="$LOG_DIR/analysis.lock"
    fi
    PREV="$ARG"
done

# Shown in the log lines, e.g. " (--source ats)"; empty without arguments
RUN_ARGS=""
if [ "$#" -gt 0 ]; then
    RUN_ARGS=" ($*)"
fi

# A deploy is waiting for the running scraper to finish (deploy.sh writes
# "<worker pid> <timestamp>"). Starting now would only delay it, so skip. A file
# whose worker is gone is stale and removed.
PENDING_FILE="$LOG_DIR/deploy.pending"
if [ -f "$PENDING_FILE" ]; then
    PENDING_PID=""
    read -r PENDING_PID _ < "$PENDING_FILE" || true
    if [ -n "$PENDING_PID" ] && kill -0 "$PENDING_PID" 2>/dev/null; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Deploy pending (PID $PENDING_PID), skipping run$RUN_ARGS." >> "$LOG_FILE"
        exit 0
    fi
    echo "$(date '+%Y-%m-%d %H:%M:%S') - Stale deploy.pending found, removing." >> "$LOG_FILE"
    rm -f "$PENDING_FILE"
fi

# Prevent overlapping runs
if [ -f "$LOCK_FILE" ]; then
    LOCK_PID=$(cat "$LOCK_FILE")
    if kill -0 "$LOCK_PID" 2>/dev/null; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Scraper already running (PID $LOCK_PID), skipping run$RUN_ARGS." >> "$LOG_FILE"
        exit 0
    else
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Stale lock file found, removing." >> "$LOG_FILE"
        rm -f "$LOCK_FILE"
    fi
fi

# Write lock file
echo $$ > "$LOCK_FILE"
trap 'rm -f "$LOCK_FILE"' EXIT

# Activate virtualenv
source "$VENV_DIR/bin/activate"

# Run scraper
echo "$(date '+%Y-%m-%d %H:%M:%S') - Starting scraper run$RUN_ARGS" >> "$LOG_FILE"
cd "$PROJECT_DIR"
python main.py "$@" >> "$LOG_FILE" 2>&1
echo "$(date '+%Y-%m-%d %H:%M:%S') - Scraper run finished$RUN_ARGS" >> "$LOG_FILE"
