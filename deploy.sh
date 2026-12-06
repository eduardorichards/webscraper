#!/bin/bash
# deploy.sh - Queue a deploy of the latest main and report its status.
#
# Runs on the server as an SSH forced command (see README "CI/CD"), so it takes
# no arguments and ignores SSH_ORIGINAL_COMMAND. Every call means "make sure
# origin/main is deployed" and is idempotent:
#
#   - Nothing to do      -> prints "Deployed <hash>", exit 0.
#   - Deploy queued or running (it may wait hours for a scraper run or a
#     backfill) -> prints its state, exit 10. The caller asks again later.
#   - Last deploy of this commit failed -> prints the log tail, exit 1. It is
#     not retried until main moves (or the state file is removed).
#   - Otherwise it queues the deploy: a detached worker (`deploy.sh --worker`,
#     started by this script only) waits for the scraper to finish, takes
#     scraper.lock so no run starts meanwhile, backs up the database
#     (scripts/backup_db.py) and deploys. While the worker
#     waits, deploy.pending makes run_scraper.sh and the backfill skip.
#
# The worker never forces: it waits as long as it takes. After
# DEPLOY_WAIT_TIMEOUT it only notifies, once, and keeps waiting.
#
# State files live in LOG_DIR: deploy.state, deploy.pending, deploy.worker.pid,
# deploy.log (all next to scraper.lock).
#
# Everything lives in functions and the script exits on the same line that
# calls main(): bash reads scripts incrementally, and `git pull` may rewrite
# this very file.

set -euo pipefail

APP_DIR="${DEPLOY_APP_DIR:-/home/edu/job-scraper}"
SERVICE="job-scraper-web"
HEALTH_RETRIES=10
HEALTH_INTERVAL="${DEPLOY_HEALTH_INTERVAL:-2}"
WAIT_POLL="${DEPLOY_WAIT_POLL:-30}"          # seconds between scraper lock checks
WAIT_TIMEOUT="${DEPLOY_WAIT_TIMEOUT:-129600}" # 36 h: longer than a backfill (~18 h)
SYSTEMCTL="${DEPLOY_SYSTEMCTL:-sudo -n systemctl}"  # -n: fail instead of prompting
BACKUP_CMD="${DEPLOY_BACKUP_CMD:-venv/bin/python -m scripts.backup_db}"

SCRIPT_PATH=""
LOG_DIR=""
LOCK_FILE=""
PENDING_FILE=""
WORKER_PID_FILE=""
STATE_FILE=""
DEPLOY_LOG=""

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $*"
}

utc_now() {
    date -u '+%Y-%m-%dT%H:%M:%SZ'
}

# Hook for deploy events (timeout, failure, success); notifications are not wired yet.
notify() {
    log "NOTIFY: $*"
}

# KEY from .env (plain KEY=value lines); never source the file here
env_value() {
    if [ -f "$APP_DIR/.env" ]; then
        sed -n "s/^$1=//p" "$APP_DIR/.env" | tail -n 1 | tr -d '[:space:]'
    fi
}

init_paths() {
    SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

    # Same resolution as run_scraper.sh: .env, then the environment, then the default
    local log_dir
    log_dir=$(env_value LOG_DIR)
    log_dir="${log_dir:-${LOG_DIR:-data/logs}}"
    case "$log_dir" in
        /*) ;;
        *) log_dir="$APP_DIR/$log_dir" ;;
    esac
    LOG_DIR="$log_dir"
    LOCK_FILE="$LOG_DIR/scraper.lock"
    PENDING_FILE="$LOG_DIR/deploy.pending"
    WORKER_PID_FILE="$LOG_DIR/deploy.worker.pid"
    STATE_FILE="$LOG_DIR/deploy.state"
    DEPLOY_LOG="$LOG_DIR/deploy.log"
}

# --- state ---------------------------------------------------------------

# write_state <pending|running|deployed|failed> <target commit> <message>
write_state() {
    local tmp="$STATE_FILE.tmp.$$"
    printf 'state=%s\ntarget=%s\nmessage=%s\nupdated=%s\n' \
        "$1" "$2" "$3" "$(utc_now)" > "$tmp"
    mv -f "$tmp" "$STATE_FILE"
}

state_get() {
    if [ -f "$STATE_FILE" ]; then
        sed -n "s/^$1=//p" "$STATE_FILE" | tail -n 1
    fi
}

report_state() {
    local target
    target=$(state_get target)
    echo "DEPLOY_STATE=$(state_get state) target=${target:0:7} $(state_get message)"
}

# PID of the live worker, empty if none
worker_pid() {
    local pid=""
    if [ -f "$WORKER_PID_FILE" ]; then
        { read -r pid < "$WORKER_PID_FILE"; } 2>/dev/null || true
    fi
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        echo "$pid"
    fi
}

# --- entry point (what the forced command runs) --------------------------

spawn_worker() {
    # Detached: no inherited stdio (the SSH session must be able to end) and
    # its own session where setsid exists, so the SSH hangup doesn't reach it
    if command -v setsid >/dev/null 2>&1; then
        setsid nohup bash "$SCRIPT_PATH" --worker </dev/null >>"$DEPLOY_LOG" 2>&1 &
    else
        nohup bash "$SCRIPT_PATH" --worker </dev/null >>"$DEPLOY_LOG" 2>&1 &
    fi
}

entry() {
    cd "$APP_DIR"
    mkdir -p "$LOG_DIR"

    if [ -n "$(worker_pid)" ]; then
        report_state
        return 10
    fi

    if ! git fetch --quiet origin main; then
        echo "DEPLOY_STATE=failed git fetch origin main failed" >&2
        return 1
    fi

    local target head state state_target
    target=$(git rev-parse origin/main)
    head=$(git rev-parse HEAD)
    state=$(state_get state)
    state_target=$(state_get target)

    if [ "$state" = "failed" ] && [ "$state_target" = "$target" ]; then
        report_state
        tail -n 20 "$DEPLOY_LOG" 2>/dev/null || true
        return 1
    fi

    # pending/running without a live worker means it died: deploy again
    if [ "$head" = "$target" ] && [ "$state" != "pending" ] && [ "$state" != "running" ]; then
        echo "DEPLOY_STATE=deployed target=${target:0:7} up to date"
        echo "Deployed $(git rev-parse --short HEAD)"
        return 0
    fi

    write_state pending "$target" "queued"
    spawn_worker
    report_state
    return 10
}

# --- worker (detached) ---------------------------------------------------

# Create the PID file atomically; false if another worker is alive
claim_worker() {
    local attempt pid
    for attempt in 1 2; do
        if (set -o noclobber; echo "$$" > "$WORKER_PID_FILE") 2>/dev/null; then
            return 0
        fi
        pid=""
        { read -r pid < "$WORKER_PID_FILE"; } 2>/dev/null || true
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            return 1
        fi
        rm -f "$WORKER_PID_FILE"
    done
    return 1
}

# Wait for the scraper lock (a cron run or a backfill) and take it, in the
# same PID format run_scraper.sh uses. Never gives up and never steals a live lock.
acquire_scraper_lock() {
    local start=$SECONDS notified=0 holder last_holder=""
    while true; do
        if (set -o noclobber; echo "$$" > "$LOCK_FILE") 2>/dev/null; then
            return 0
        fi
        holder=""
        { read -r holder < "$LOCK_FILE"; } 2>/dev/null || true
        if [ -z "$holder" ]; then
            :  # Being written right now, or gone: look again
        elif kill -0 "$holder" 2>/dev/null; then
            if [ "$holder" != "$last_holder" ]; then
                last_holder="$holder"
                log "Waiting for the scraper (PID $holder) to finish"
                write_state pending "$(state_get target)" "waiting for scraper run (PID $holder) to finish"
            fi
        else
            log "Stale lock file (PID $holder), removing."
            rm -f "$LOCK_FILE"
            continue
        fi
        if [ "$notified" -eq 0 ] && [ $((SECONDS - start)) -ge "$WAIT_TIMEOUT" ]; then
            notified=1
            log "Still waiting after ${WAIT_TIMEOUT}s; the deploy stays pending."
            notify "Deploy of $(state_get target | cut -c1-7) is still pending after ${WAIT_TIMEOUT}s: the scraper lock is held (PID ${holder:-?}). It will deploy when the run ends."
        fi
        sleep "$WAIT_POLL"
    done
}

worker_cleanup() {
    local holder=""
    { read -r holder < "$LOCK_FILE"; } 2>/dev/null || true
    if [ "$holder" = "$$" ]; then
        rm -f "$LOCK_FILE"
    fi
    rm -f "$PENDING_FILE" "$WORKER_PID_FILE"
}

# The deploy itself. set -e does not apply here (the caller tests the result),
# so every step checks its own status.
deploy_release() {
    local old_commit new_commit
    old_commit=$(git rev-parse HEAD) || return 1
    git pull --ff-only || return 1
    new_commit=$(git rev-parse HEAD) || return 1

    if ! git diff --quiet "$old_commit" "$new_commit" -- requirements.txt; then
        echo "requirements.txt changed, installing dependencies"
        venv/bin/pip install -r requirements.txt || return 1
    fi

    # Consistent copy of the database (SQLite backup API) with the scraper idle:
    # we hold scraper.lock. It skips (exit 0) when the disk is low; a failed
    # backup stops the deploy before anything restarts.
    echo "Backing up the database"
    # BACKUP_CMD and SYSTEMCTL are meant to word-split
    # shellcheck disable=SC2086
    if ! $BACKUP_CMD; then
        echo "Database backup failed; not restarting the web app" >&2
        return 1
    fi

    # shellcheck disable=SC2086
    $SYSTEMCTL restart "$SERVICE" || return 1

    local port attempt
    port=$(env_value PORT)
    port="${port:-5000}"
    for attempt in $(seq 1 "$HEALTH_RETRIES"); do
        sleep "$HEALTH_INTERVAL"
        if curl -fsS -o /dev/null "http://localhost:${port}/"; then
            echo "Health check passed on port ${port}"
            return 0
        fi
        echo "Health check attempt ${attempt}/${HEALTH_RETRIES} failed"
    done

    echo "Health check failed: http://localhost:${port}/ did not respond" >&2
    return 1
}

worker() {
    cd "$APP_DIR"
    mkdir -p "$LOG_DIR"
    claim_worker || return 0
    trap worker_cleanup EXIT
    trap 'exit 143' TERM INT HUP

    # From here on cron runs and the backfill skip
    printf '%s %s\n' "$$" "$(utc_now)" > "$PENDING_FILE"
    log "Deploy worker started (PID $$, target $(state_get target | cut -c1-7))"

    acquire_scraper_lock
    write_state running "$(state_get target)" "deploying"
    log "Deploying"

    local rc=0 commit
    deploy_release || rc=$?
    if [ "$rc" -eq 0 ]; then
        commit=$(git rev-parse HEAD)
        write_state deployed "$commit" "Deployed ${commit:0:7}"
        log "Deployed ${commit:0:7}"
        notify "Deployed ${commit:0:7}"
    else
        # Keyed by origin/main so the same commit is not retried on every call
        commit=$(git rev-parse origin/main)
        write_state failed "$commit" "Deploy of ${commit:0:7} failed"
        log "Deploy of ${commit:0:7} failed"
        notify "Deploy of ${commit:0:7} failed (see $DEPLOY_LOG)"
    fi
    return "$rc"
}

main() {
    init_paths
    if [ "${1:-}" = "--worker" ]; then
        worker
    else
        entry
    fi
}

main "$@"; exit $?
