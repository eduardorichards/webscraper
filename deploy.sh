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
#     started by this script only) waits for the scraper and for the analysis
#     (`main.py --phase analyze`) to finish, takes scraper.lock and analysis.lock
#     so no run starts meanwhile, backs up the database
#     (scripts/backup_db.py), applies pending schema migrations
#     (scripts/migrate.py), deploys, and checks /healthz and /. If anything
#     fails after the pull, it puts the previous commit back (and its
#     dependencies) and restarts the web app if it had been restarted. While the worker
#     waits, deploy.pending makes run_scraper.sh and the backfill skip.
#
# The worker never forces: it waits as long as it takes. After
# DEPLOY_WAIT_TIMEOUT it only notifies, once, and keeps waiting.
#
# State files live in LOG_DIR: deploy.state, deploy.pending, deploy.worker.pid,
# deploy.log (all next to scraper.lock and analysis.lock).
#
# Everything lives in functions and the script exits on the same line that
# calls main(): bash reads scripts incrementally, and `git pull` may rewrite
# this very file.

set -euo pipefail

APP_DIR="${DEPLOY_APP_DIR:-/home/edu/job-scraper}"
SERVICE="job-scraper-web"
HEALTH_RETRIES="${DEPLOY_HEALTH_RETRIES:-10}"
HEALTH_INTERVAL="${DEPLOY_HEALTH_INTERVAL:-2}"
# Per-request limits: / renders the whole page (~7 s today), so be generous
HEALTH_TIMEOUT="${DEPLOY_HEALTH_TIMEOUT:-30}"            # /healthz
HEALTH_PAGE_TIMEOUT="${DEPLOY_HEALTH_PAGE_TIMEOUT:-60}"  # /
WAIT_POLL="${DEPLOY_WAIT_POLL:-30}"          # seconds between scraper lock checks
WAIT_TIMEOUT="${DEPLOY_WAIT_TIMEOUT:-129600}" # 36 h: longer than a backfill (~18 h)
SYSTEMCTL="${DEPLOY_SYSTEMCTL:-sudo -n systemctl}"  # -n: fail instead of prompting
BACKUP_CMD="${DEPLOY_BACKUP_CMD:-venv/bin/python -m scripts.backup_db}"
# We hold scraper.lock and analysis.lock here, so heavy migrations may run (--assume-idle)
MIGRATE_CMD="${DEPLOY_MIGRATE_CMD:-venv/bin/python -m scripts.migrate --allow-heavy --assume-idle}"
# Telegram settings: KEY=value lines in this file (outside git, mode 600), see README
NOTIFY_FILE="${DEPLOY_NOTIFY_FILE:-}"            # default: $APP_DIR/.deploy-notify
NOTIFY_URL="${DEPLOY_NOTIFY_URL:-https://api.telegram.org}"
PYTHON="${DEPLOY_PYTHON:-python3}"            # builds the virtualenvs (server: 3.8)
KEEP_RELEASES="${DEPLOY_KEEP_RELEASES:-5}"

SCRIPT_PATH=""
LOG_DIR=""
LOCK_FILE=""
ANALYSIS_LOCK_FILE=""
PENDING_FILE=""
WORKER_PID_FILE=""
STATE_FILE=""
DEPLOY_LOG=""
RELEASES_DIR=""
VENVS_DIR=""
CURRENT_LINK=""
MODE_FILE=""
RESTARTED=0      # the web app was restarted by this deploy
ROLLBACK_NOTE="" # what the rollback did, for the state message

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $*"
}

utc_now() {
    date -u '+%Y-%m-%dT%H:%M:%SZ'
}

# Value of KEY in a file of plain KEY=value lines; never source such a file
file_value() {
    if [ -f "$1" ]; then
        sed -n "s/^$2=//p" "$1" | tail -n 1 | tr -d '[:space:]'
    fi
}

telegram_configured() {
    [ -n "$(file_value "$NOTIFY_FILE" TELEGRAM_BOT_TOKEN)" ] \
        && [ -n "$(file_value "$NOTIFY_FILE" TELEGRAM_CHAT_ID)" ]
}

# Send $1 to the Telegram chat from the settings file. Returns non-zero if the
# request failed. The token travels in a curl config on stdin, so it is in
# neither the process list nor an error message.
send_telegram() {
    local token chat_id
    token=$(file_value "$NOTIFY_FILE" TELEGRAM_BOT_TOKEN)
    chat_id=$(file_value "$NOTIFY_FILE" TELEGRAM_CHAT_ID)
    printf 'url = "%s/bot%s/sendMessage"\n' "$NOTIFY_URL" "$token" \
        | curl -fsS -o /dev/null --max-time 15 -K - \
            --data-urlencode "chat_id=$chat_id" \
            --data-urlencode "text=$1" 2>&1 | sed "s/$token/<token>/g" >&2
    return "${PIPESTATUS[1]}"
}

# Deploy events (success, failure and rollback, long wait): always logged; sent
# to Telegram when it is configured. A failed notification never fails a deploy.
notify() {
    log "NOTIFY: $*"
    if telegram_configured; then
        send_telegram "[$(hostname -s)] $*" || log "The Telegram notification could not be sent"
    fi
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
    ANALYSIS_LOCK_FILE="$LOG_DIR/analysis.lock"
    PENDING_FILE="$LOG_DIR/deploy.pending"
    WORKER_PID_FILE="$LOG_DIR/deploy.worker.pid"
    STATE_FILE="$LOG_DIR/deploy.state"
    DEPLOY_LOG="$LOG_DIR/deploy.log"
    RELEASES_DIR="$APP_DIR/releases"
    VENVS_DIR="$APP_DIR/venvs"
    CURRENT_LINK="$APP_DIR/current"
    MODE_FILE="$APP_DIR/.releases-enabled"
    NOTIFY_FILE="${NOTIFY_FILE:-$APP_DIR/.deploy-notify}"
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
    head=$(live_commit)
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
        echo "Deployed ${target:0:7}"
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

# Wait for a lock file (a cron run or a backfill) and take it, in the same PID
# format run_scraper.sh uses. Never gives up and never steals a live lock.
# $1: lock file, $2: who holds it ("the scraper", "the analysis"), $3: what to
# call the lock in messages ("scraper", "analysis").
acquire_lock_file() {
    local lock_file="$1" who="$2" name="$3"
    local start=$SECONDS notified=0 holder last_holder=""
    while true; do
        if (set -o noclobber; echo "$$" > "$lock_file") 2>/dev/null; then
            return 0
        fi
        holder=""
        { read -r holder < "$lock_file"; } 2>/dev/null || true
        if [ -z "$holder" ]; then
            :  # Being written right now, or gone: look again
        elif kill -0 "$holder" 2>/dev/null; then
            if [ "$holder" != "$last_holder" ]; then
                last_holder="$holder"
                log "Waiting for $who (PID $holder) to finish"
                write_state pending "$(state_get target)" "waiting for $name run (PID $holder) to finish"
            fi
        else
            log "Stale lock file (PID $holder), removing."
            rm -f "$lock_file"
            continue
        fi
        if [ "$notified" -eq 0 ] && [ $((SECONDS - start)) -ge "$WAIT_TIMEOUT" ]; then
            notified=1
            log "Still waiting after ${WAIT_TIMEOUT}s; the deploy stays pending."
            notify "⏳ Deploy of $(state_get target | cut -c1-7) is still pending after ${WAIT_TIMEOUT}s: the $name lock is held (PID ${holder:-?}). It will deploy when the run ends."
        fi
        sleep "$WAIT_POLL"
    done
}

# The scraper lock first and the analysis lock second, always: scripts/backfill_apply_type.py
# (acquire_both) takes them in the same order, so nobody waits for someone who waits for them.
acquire_scraper_lock() {
    acquire_lock_file "$LOCK_FILE" "the scraper" "scraper"
}

acquire_analysis_lock() {
    acquire_lock_file "$ANALYSIS_LOCK_FILE" "the analysis" "analysis"
}

worker_cleanup() {
    local holder=""
    { read -r holder < "$ANALYSIS_LOCK_FILE"; } 2>/dev/null || true
    if [ "$holder" = "$$" ]; then
        rm -f "$ANALYSIS_LOCK_FILE"
    fi
    holder=""
    { read -r holder < "$LOCK_FILE"; } 2>/dev/null || true
    if [ "$holder" = "$$" ]; then
        rm -f "$LOCK_FILE"
    fi
    rm -f "$PENDING_FILE" "$WORKER_PID_FILE"
}

restart_service() {
    # SYSTEMCTL is meant to word-split ("sudo -n systemctl")
    # shellcheck disable=SC2086
    $SYSTEMCTL restart "$SERVICE"
}

# Reinstall dependencies if requirements.txt differs between two commits
# (the checkout must be at the second one)
install_deps_if_changed() {
    if ! git diff --quiet "$1" "$2" -- requirements.txt; then
        echo "requirements.txt changed, installing dependencies"
        venv/bin/pip install -r requirements.txt || return 1
    fi
}

# Both must answer 200 within the limits: /healthz (database readable) and /
# (the page renders, slow today). Retries while the app starts.
check_health() {
    local port=$1 attempt
    for attempt in $(seq 1 "$HEALTH_RETRIES"); do
        sleep "$HEALTH_INTERVAL"
        if curl -fsS -o /dev/null --max-time "$HEALTH_TIMEOUT" "http://localhost:${port}/healthz" \
            && curl -fsS -o /dev/null --max-time "$HEALTH_PAGE_TIMEOUT" "http://localhost:${port}/"; then
            echo "Health check passed on port ${port}"
            return 0
        fi
        echo "Health check attempt ${attempt}/${HEALTH_RETRIES} failed"
    done
    echo "Health check failed: /healthz and / on port ${port} did not both answer 200" >&2
    return 1
}

# Everything after the pull. set -e does not apply here (the caller tests the
# result), so every step checks its own status.
apply_release() {
    local old_commit=$1 new_commit=$2 port
    install_deps_if_changed "$old_commit" "$new_commit" || return 1

    # Consistent copy of the database (SQLite backup API) with the scraper idle:
    # we hold scraper.lock. It skips (exit 0) when the disk is low; a failed
    # backup stops the deploy before anything restarts.
    echo "Backing up the database"
    # BACKUP_CMD is meant to word-split
    # shellcheck disable=SC2086
    if ! $BACKUP_CMD; then
        echo "Database backup failed; not restarting the web app" >&2
        return 1
    fi

    # Pending schema migrations (backward compatible by rule, so the code that
    # is still running keeps working), after the backup and before the restart
    echo "Applying database migrations"
    # MIGRATE_CMD is meant to word-split
    # shellcheck disable=SC2086
    if ! $MIGRATE_CMD; then
        echo "Database migration failed; not restarting the web app" >&2
        return 1
    fi

    RESTARTED=1  # Even a failing restart may have stopped the service
    restart_service || return 1

    # PORT from .env (plain KEY=value lines)
    port=$(env_value PORT)
    check_health "${port:-5000}"
}

# Put the previous commit (and its dependencies) back. If the web app had been
# restarted, restart it and check it again. Sets ROLLBACK_NOTE.
rollback_release() {
    local old_commit=$1 new_commit=$2 port
    echo "Rolling back ${new_commit:0:7} -> ${old_commit:0:7}" >&2
    if ! git reset --hard "$old_commit"; then
        ROLLBACK_NOTE="rollback failed: git reset to ${old_commit:0:7}; the checkout is at ${new_commit:0:7}"
        return 1
    fi
    if ! install_deps_if_changed "$new_commit" "$old_commit"; then
        ROLLBACK_NOTE="rolled back the code to ${old_commit:0:7} but reinstalling its dependencies failed"
        return 1
    fi
    if [ "$RESTARTED" -eq 0 ]; then
        ROLLBACK_NOTE="rolled back to ${old_commit:0:7} (the web app was not restarted)"
        return 0
    fi
    port=$(env_value PORT)
    if restart_service && check_health "${port:-5000}"; then
        ROLLBACK_NOTE="rolled back to ${old_commit:0:7}, healthy"
        return 0
    fi
    ROLLBACK_NOTE="rolled back to ${old_commit:0:7} but it is NOT healthy: check the web app"
    return 1
}

# In-place mode: pull, deploy, and undo the pull if anything fails. Returns
# non-zero whenever the new version is not live.
deploy_release_in_place() {
    local old_commit new_commit
    ROLLBACK_NOTE=""
    RESTARTED=0
    old_commit=$(git rev-parse HEAD) || return 1
    git pull --ff-only || return 1
    new_commit=$(git rev-parse HEAD) || return 1

    if apply_release "$old_commit" "$new_commit"; then
        return 0
    fi
    if [ "$old_commit" = "$new_commit" ]; then
        ROLLBACK_NOTE="nothing to roll back to"
        return 1
    fi
    rollback_release "$old_commit" "$new_commit" || true
    return 1
}

# --- release directories (modes: see "Release directories" in the README) ---
#
# BASE ($APP_DIR) keeps data/, .env, the git checkout and this script. Each
# deployed commit is exported to releases/<12 chars of the hash>/ with symlinks
# to the shared data/ and .env and to a virtualenv shared by every release with
# the same requirements.txt (venvs/<hash of requirements.txt>). `current` is an
# atomic symlink to the live release: cron and systemd use it, and a rollback
# is just pointing it at the previous release. Active only while
# $APP_DIR/.releases-enabled exists; without it the deploy works in the old
# in-place way (git pull in the checkout), so this can be merged first and
# switched on after the cron and systemd changes.

releases_mode() {
    [ -f "$MODE_FILE" ]
}

# Full hash of the version that is live
live_commit() {
    if releases_mode; then
        if [ -f "$CURRENT_LINK/.commit" ]; then
            cat "$CURRENT_LINK/.commit"
        fi
    else
        git rev-parse HEAD
    fi
}

# First 12 hex chars of the SHA-256 of stdin
sha256_short() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum | cut -c1-12
    else
        shasum -a 256 | cut -c1-12
    fi
}

# Replace the symlink $2 so that it points at $1 in one rename: at no moment
# does it not exist. (mv -T on GNU, mv -h on BSD/macOS: don't follow $2.)
atomic_symlink() {
    local tmp="$2.tmp.$$" flag="-h"
    if mv --version 2>/dev/null | grep -q GNU; then
        flag="-T"
    fi
    rm -f "$tmp"
    ln -s "$1" "$tmp"
    mv -f "$flag" "$tmp" "$2"
}

# Directory the `current` symlink points to, empty if there is none
current_release_dir() {
    if [ -L "$CURRENT_LINK" ]; then
        readlink "$CURRENT_LINK"
    fi
}

# virtualenv for a requirements.txt, created once and reused by every release
# with the same file. Prints its path (everything else goes to stderr).
build_venv() {
    local venv
    venv="$VENVS_DIR/$(sha256_short < "$1")"
    if [ -f "$venv/.ok" ]; then
        echo "$venv"
        return 0
    fi
    rm -rf "$venv"
    mkdir -p "$VENVS_DIR"
    echo "Creating the virtualenv ${venv##*/}" >&2
    "$PYTHON" -m venv "$venv" >&2 || return 1
    "$venv/bin/pip" install -r "$1" >&2 || return 1
    touch "$venv/.ok"
    echo "$venv"
}

# Export a commit to releases/<id>/ (once; an existing complete one is reused).
# Prints the directory.
build_release() {
    local commit=$1 dir partial venv
    dir="$RELEASES_DIR/${commit:0:12}"
    if [ -f "$dir/.commit" ]; then
        echo "$dir"
        return 0
    fi
    partial="$dir.partial"
    mkdir -p "$RELEASES_DIR"
    rm -rf "$partial" "$dir"
    mkdir "$partial"
    echo "Building release ${commit:0:7}" >&2
    git archive "$commit" | tar -x -C "$partial" || return 1
    venv=$(build_venv "$partial/requirements.txt") || return 1
    ln -s "$venv" "$partial/venv"
    ln -s "$APP_DIR/data" "$partial/data"
    if [ -e "$APP_DIR/.env" ]; then
        ln -s "$APP_DIR/.env" "$partial/.env"
    fi
    echo "$commit" > "$partial/.commit"
    mv "$partial" "$dir"
    echo "$dir"
}

# Mark a release as having been live. The number orders releases (mtimes tie).
mark_deployed() {
    local n=0
    if [ -f "$RELEASES_DIR/.seq" ]; then
        read -r n < "$RELEASES_DIR/.seq" || true
    fi
    n=$((n + 1))
    echo "$n" > "$RELEASES_DIR/.seq"
    echo "$n" > "$1/.deployed"
}

# "<sequence> <dir>" of every release that has been live, newest first
deployed_releases() {
    local marker
    for marker in "$RELEASES_DIR"/*/.deployed; do
        if [ -f "$marker" ]; then
            echo "$(cat "$marker") $(dirname "$marker")"
        fi
    done | sort -rn
}

# Newest release that has been live other than $1; empty if none
previous_release_dir() {
    local seq dir
    while read -r seq dir; do
        if [ "$dir" != "$1" ]; then
            echo "$dir"
            return 0
        fi
    done < <(deployed_releases)
}

# Keep the live release and the newest KEEP_RELEASES that have been live;
# delete the rest (and unfinished builds), then the virtualenvs nobody uses.
prune_releases() {
    local live seq dir kept=0 entry venv
    live=$(current_release_dir)
    local keep_list=" $live "
    while read -r seq dir; do
        if [ "$kept" -lt "$KEEP_RELEASES" ]; then
            keep_list="$keep_list$dir "
            kept=$((kept + 1))
        fi
    done < <(deployed_releases)
    for entry in "$RELEASES_DIR"/*; do
        if [ -d "$entry" ] && [[ "$keep_list" != *" $entry "* ]]; then
            echo "Removing old release ${entry##*/}"
            rm -rf "$entry"
        fi
    done
    local used=" "
    for entry in "$RELEASES_DIR"/*; do
        if [ -L "$entry/venv" ]; then
            used="$used$(readlink "$entry/venv") "
        fi
    done
    for venv in "$VENVS_DIR"/*; do
        if [ -d "$venv" ] && [[ "$used" != *" $venv "* ]]; then
            echo "Removing unused virtualenv ${venv##*/}"
            rm -rf "$venv"
        fi
    done
}

# Releases-mode deploy: build the release, back up, switch `current`, restart
# and check; on failure, point `current` back at the previous release.
deploy_release_releases() {
    local target new_dir prev_dir
    ROLLBACK_NOTE=""
    RESTARTED=0
    git fetch --quiet origin main || return 1
    target=$(git rev-parse origin/main) || return 1
    prev_dir=$(current_release_dir)
    new_dir=$(build_release "$target") || return 1

    # Backup with the new release's code and venv (data/ is shared), before
    # anything is switched: a failure here leaves the live release untouched.
    echo "Backing up the database"
    # BACKUP_CMD is meant to word-split
    # shellcheck disable=SC2086
    if ! (cd "$new_dir" && $BACKUP_CMD); then
        echo "Database backup failed; nothing was switched" >&2
        ROLLBACK_NOTE="nothing was switched"
        return 1
    fi

    # Pending schema migrations, run by the new release's code and venv.
    # Backward compatible by rule: the live release keeps working on them, and
    # so does the previous one if we roll back.
    echo "Applying database migrations"
    # MIGRATE_CMD is meant to word-split
    # shellcheck disable=SC2086
    if ! (cd "$new_dir" && $MIGRATE_CMD); then
        echo "Database migration failed; nothing was switched" >&2
        ROLLBACK_NOTE="nothing was switched"
        return 1
    fi

    atomic_symlink "$new_dir" "$CURRENT_LINK" || return 1
    RESTARTED=1
    local port
    port=$(env_value PORT)
    if restart_service && check_health "${port:-5000}"; then
        mark_deployed "$new_dir"
        # Keep the checkout (and so this script) in step with main; not needed
        # to run the release, so a failure here is only a warning
        git merge --ff-only --quiet origin/main || echo "Warning: could not fast-forward the checkout" >&2
        prune_releases
        return 0
    fi

    if [ -z "$prev_dir" ] || [ "$prev_dir" = "$new_dir" ]; then
        ROLLBACK_NOTE="nothing to roll back to"
        return 1
    fi
    echo "Rolling back ${new_dir##*/} -> ${prev_dir##*/}" >&2
    if atomic_symlink "$prev_dir" "$CURRENT_LINK" && restart_service && check_health "${port:-5000}"; then
        ROLLBACK_NOTE="rolled back to ${prev_dir##*/}, healthy"
    else
        ROLLBACK_NOTE="rolled back to ${prev_dir##*/} but it is NOT healthy: check the web app"
    fi
    return 1
}

# --- commands run by hand on the server (the forced command never sends args) ---

# deploy.sh --bootstrap: build the first release from the checkout's HEAD and
# point `current` at it, without switching to releases mode.
bootstrap_command() {
    cd "$APP_DIR"
    local commit dir
    commit=$(git rev-parse HEAD)
    dir=$(build_release "$commit")
    if [ ! -f "$dir/.deployed" ]; then
        mark_deployed "$dir"
    fi
    atomic_symlink "$dir" "$CURRENT_LINK"
    cat <<MSG
Release ${commit:0:7} built and current -> $dir
Next, in this order (see README "Release directories"):
  1. crontab: use $CURRENT_LINK/run_scraper.sh
  2. systemd: install job-scraper-web.service from $CURRENT_LINK, daemon-reload, restart
  3. touch $MODE_FILE
MSG
}

# deploy.sh --notify-test: send a test message to check the Telegram settings.
notify_test_command() {
    if ! telegram_configured; then
        echo "Not configured: $NOTIFY_FILE needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID" >&2
        return 1
    fi
    if send_telegram "[$(hostname -s)] 🔔 Test message from deploy.sh"; then
        echo "Test message sent"
    else
        echo "Could not send the message (wrong token or chat id, or no network)" >&2
        return 1
    fi
}

# deploy.sh --rollback: point `current` at the previous release and restart.
rollback_command() {
    cd "$APP_DIR"
    if ! releases_mode; then
        echo "Not in releases mode ($MODE_FILE is missing)" >&2
        return 1
    fi
    if [ -n "$(worker_pid)" ]; then
        echo "A deploy is running (PID $(worker_pid)); wait for it to end" >&2
        return 1
    fi
    local live prev port
    live=$(current_release_dir)
    prev=$(previous_release_dir "$live")
    if [ -z "$prev" ]; then
        echo "There is no previous release" >&2
        return 1
    fi
    atomic_symlink "$prev" "$CURRENT_LINK"
    port=$(env_value PORT)
    restart_service
    # Don't let the next call of deploy.sh deploy the bad commit again
    write_state failed "$(git rev-parse origin/main)" "manual rollback to ${prev##*/}"
    check_health "${port:-5000}"
    echo "Rolled back to ${prev##*/}. Calls of deploy.sh won't redeploy $(git rev-parse --short origin/main) until main moves."
}

deploy_release() {
    if releases_mode; then
        deploy_release_releases
    else
        deploy_release_in_place
    fi
}

# First line of a commit message (empty if unknown)
commit_subject() {
    git log -1 --format=%s "$1" 2>/dev/null || true
}

# 🚨 when the rollback also left the web app unhealthy, ❌ otherwise
failure_icon() {
    case "$ROLLBACK_NOTE" in
        *"NOT healthy"*|*"rollback failed"*) echo "🚨" ;;
        *) echo "❌" ;;
    esac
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
    acquire_analysis_lock
    write_state running "$(state_get target)" "deploying"
    log "Deploying"

    local rc=0 commit
    deploy_release || rc=$?
    if [ "$rc" -eq 0 ]; then
        commit=$(live_commit)
        write_state deployed "$commit" "Deployed ${commit:0:7}"
        log "Deployed ${commit:0:7}"
        notify "✅ Deployed ${commit:0:7}: $(commit_subject "$commit")"
    else
        # Keyed by origin/main so the same commit is not retried on every call
        commit=$(git rev-parse origin/main)
        write_state failed "$commit" "Deploy of ${commit:0:7} failed${ROLLBACK_NOTE:+; $ROLLBACK_NOTE}"
        log "Deploy of ${commit:0:7} failed${ROLLBACK_NOTE:+; $ROLLBACK_NOTE}"
        notify "$(failure_icon) Deploy of ${commit:0:7} failed${ROLLBACK_NOTE:+; $ROLLBACK_NOTE}. $(commit_subject "$commit") (see $DEPLOY_LOG)"
    fi
    return "$rc"
}

main() {
    init_paths
    case "${1:-}" in
        --worker) worker ;;
        --bootstrap) bootstrap_command ;;
        --rollback) rollback_command ;;
        --notify-test) notify_test_command ;;
        *) entry ;;
    esac
}

main "$@"; exit $?
