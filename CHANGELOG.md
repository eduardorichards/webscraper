# Changelog

Newest first, grouped by date. Every PR adds its entry under the date it was written, in the same
PR (see "Changelog" in `CLAUDE.md`). Entries start with the PR number, say what changed and why,
and mention anything that needs action on deploy.

## 2026-12-15

- #32 LinkedIn request metrics for tuning the pace. New `request_stats` table (migration 4, empty;
  hourly rows per `search` / `detail`): requests, HTTP 429 answers, seconds waited before retries
  and how each fetch ended (`ok`, `closed`, `gave_up` after the 429 retries, `error`), written by the
  scrapers after each template / job. Exposed as `jobscraper_linkedin_*` in `/metrics`, with four
  new Grafana panels. Why: the 429 counts were only in the log, and `jobscraper_jobs` counts jobs
  that ran out of retries (saved without a description) as analyzed. **Action:** none (the deploy
  applies the migration); counts start at the deploy. Grafana on the Mac reads the dashboard from
  the checkout, so the panels appear once it has this JSON (`git pull` on `main`).
- #31 Title filter for the analysis queue. New `skipped_jobs` table (migration 3, empty) and
  `scripts/skip_jobs.py` (skip / `--undo` / `--list`); before each pass the queued jobs are filtered by
  title with no request: `config/title_filter.json` words (`always_skip`: Lead, Manager, Gerente, Sales,
  Marketing...; `never_skip`: Salesforce, security, data...) and a model trained on the analyzed jobs
  (`config/title_model.json`, `scripts/train_title_filter.py`). Skipped jobs are recorded with the
  reason; the likeliest ones are analyzed first. `TITLE_FILTER=false` turns it off. Metric
  `jobscraper_skipped_jobs` and a Grafana stat. Why: ~63% of a 946-job queue was out of scope and
  most detail requests end up waiting out HTTP 429s. **Action:** none for the deploy (the first
  pass after it filters the current queue); retrain the model on the server data now and then.
- #29 `observability/install.sh`: fixed `tmp: unbound variable` on exit and the targets list of
  `--status` (read with python3 instead of sed). Re-running the script is safe.
- #28 Catch-up window: each LinkedIn search template looks back from its last ok run (plus 1 h)
  instead of a fixed 2 h, up to `SEARCH_CATCHUP_MAX_HOURS` (12; 0 = off), so skipped or failed runs
  (a deploy, a 429 block) don't leave a gap in the postings. Unchanged at the normal hourly
  cadence. `time_posted` accepts seconds (`f_TPR=r<seconds>`, checked on LinkedIn). Expect extra
  detail requests right after an outage.
- #27 Docs: the `check_health` cron line in README and CLAUDE.md now matches the server
  (`cd .../current`, output to `data/logs/health.log`). No code change.
- #26 New `observability/grafana/`: docker-compose Grafana for the Mac with the VictoriaMetrics
  datasource and a "Job scraper" dashboard provisioned from files (bound to localhost). No server
  or app change; needs #25 installed on the server.
- #25 New `observability/`: `install.sh` installs VictoriaMetrics (90 days, scrapes `/metrics`,
  node_exporter and itself every 30 s) and node_exporter as systemd services on the server, pinned
  binaries with checksums, listening on the Tailscale IP / localhost only. Nothing changes in the
  app or the deploy. **Action:** run `sudo ./observability/install.sh` on the server once (README
  "Storing the metrics").
- #24 The `--phase analyze` pass stops before its next job when a deploy is pending
  (`deploy.pending` names a live worker). Before, the deploy waited for the pass to use up its 45
  min budget, and the hourly searches skip while a deploy is pending: two merges on 2026-12-15 cost
  two searches in a row (a gap in the postings). Bare runs and the backfills don't yield. New
  `utils/process_locks.py` (`live_pid()`), also used by `/metrics`. No action on deploy.
- #23 `GET /metrics` in the web app (Prometheus format): scraper totals read from the database
  (runs by source and status, new jobs, per-template counters, last ok run, analysis queue size and
  oldest job, database / WAL size, locks, pending deploy) and the web app's own request count and
  latency. Only for localhost and the tailnet; 404 for anything else or any request carrying proxy
  headers. New dependency `prometheus-client` (0.20-0.21, Python 3.8): the deploy installs it.
  First step of the observability stack (nothing scrapes it yet).
- #22 Outage alert: `scripts/check_health.py` (cron every 30 min) sends a Telegram message when no
  LinkedIn search has finished `ok` for `HEALTH_MAX_HOURS` (3), reminders every
  `HEALTH_REMIND_HOURS` (24), and a message on recovery. Reads `search_runs` read-only, reuses
  `.deploy-notify`, quiet during pending deploys. On deploy: add the cron line from the README
  ("Outage alert") to the server's crontab; nothing is sent until then.
- #21 SQLite now runs in WAL mode: `migrate()` (run by every deploy, scraper idle) switches the
  database with `PRAGMA journal_mode=WAL` and empties the `-wal` file at the end. Readers and
  writers (search + analysis + web app) no longer block each other, so a slow page can't make a
  commit fail with `database is locked`. The mode is stored in the file, so the previous release
  keeps working on it after a rollback. A switch that fails (database still locked after 60 s) is
  only logged and retried at the next deploy. On deploy: `jobs_master.db-wal` and `-shm` appear
  next to the database; copy a database only with the backup script (restore steps already remove
  stale ones).
- #20 The changelog rule no longer has an "Unreleased" section or a step after the merge: entries
  go under the day they are written, with the PR number predicted from the last one. No action on
  deploy.

## 2026-12-14

- #19 Cleanup: removed the no-op `skip_analyzed` parameter of `KeywordMatcher.analyze_jobs()` /
  `analyze_keywords()` (the queue is always the jobs without a `job_posts` row); set
  `active: false` on Resilient (`ats:lever:resilientco` answered 404 on every run); deleted the
  unused one-off `backfill_company_urls.py` and `migrations/migrate_db.py` (in git history); README
  "Project Structure", "Database" and "Aggregators" now match the code (migrations run in the
  deploy, not on every `SQLiteStorage()`); added `tests/test_keyword_analyzer.py`. Known, left
  as is: `KeywordAnalyzer` never matches a keyword that starts or ends with a symbol (`C++`,
  `.NET`, `C#`) because of `\b`; no configured keyword is affected and a fix needs a
  `SCORER_VERSION` bump. No action on deploy.
- #18 The analysis queue is newest first (numeric `linkedin_job_id` descending; it was ascending, so
  oldest first). With the time budget per pass, a backlog no longer keeps the freshest postings
  waiting. No action on deploy.

## 2026-12-13

- #17 Search and analysis can run as two cron jobs: `main.py --phase search` (hourly) and
  `--phase analyze` (every 15 min), each with its own lock (`scraper.lock`, `analysis.lock`), so a
  slow analysis (detail pages wait out HTTP 429s: runs of 2-5 h, next searches skipped) never
  blocks a search. `--phase analyze` stops before its next job after `ANALYSIS_MAX_MINUTES`
  (default 45; the next pass continues). `deploy.sh`, `scripts/migrate.py` and both backfills take
  both locks (scraper first). A bare `main.py` / `run_scraper.sh` still does both phases in one
  run. Server crontab switched to the two lines on 2026-12-13.
- #16 Rate-limit diagnostics: each run logs, in `scraper.log`, a summary of its requests and how
  many got a 429 (`Search requests: ...` at the end of the search, `Detail requests: ...` at the
  end of the analysis), plus the `Retry-After` of every 429 (LinkedIn sends none) and all the
  headers of the first one. Searches and detail pages use one `requests.Session`, and the detail
  scraper keeps one User-Agent per run instead of a random one per request. The pace and the
  60 s retry wait are unchanged.
- #15 Mid-Senior is now a target level: searches request `f_E` 1-4 and "Hide above my level" hides
  only Director / Executive by the seniority field (Senior / Lead titles are still hidden by title).
  Production: more jobs shown and shortlisted, more detail requests.
- Added this changelog and the rule in `CLAUDE.md` that every session records its changes here.

## 2026-12-07

- #14 Every connection waits up to 60 s for a database lock instead of SQLite's default 5 s
  (the summary-table deploy had failed with `database is locked` at the migration's `COMMIT`).
- #13 The job list reads `job_summary_cache`, a precomputed and indexed table, instead of the
  window-function view (default page ~1.2 s → ~0.17 s). `migrate()` rebuilds it on every deploy.
- #12 `scripts/search_coverage.py`: read-only report of how often searches hit the page limit.

## 2026-12-06

- #11 `scripts/backfill_search.py`: official deep search backfill that respects the scraper lock
  and pending deploys.
- #10 Docs for the deploy flow, manual operations and branch protection.
- #9 Deploy events are sent to Telegram (`.deploy-notify`, `./deploy.sh --notify-test`).
- #8 Versioned schema migrations (`schema_migrations`), applied by the deploy through
  `scripts/migrate.py`.
- #7 Deploys into release directories with an atomic `current` symlink and `--rollback`.
- #6 `/healthz` and automatic rollback of failed deploys.
- #5 Fixed flaky `schedule_runs` checkpoint tests.
- #4 Database backup before each deploy (`scripts/backup_db.py`, rotation).
- #3 Server-side deploy queue that waits for the running scraper.

## 2026-11-17

- ATS sources: Greenhouse, Lever and Ashby boards from `config/companies.json`
  (`python main.py --source ats`, daily cron); Webflow and Stensul read from Ashby.
- `run_scraper.sh` forwards its arguments to `main.py`.
- `schedule_runs` / `job_reviews` tables and APIs to track scheduled application runs.
- Keywords updated for the current CV, per-keyword score capped (`SCORER_VERSION` 2); search
  templates re-prioritized, search window widened to 2h.
- Grid Dynamics Careers reposts hidden; `/api/shortlist` default `min_score` raised to 29.

## 2026-11-16

- "Hide above my level" also filters by title (Senior, Lead, Staff, ...).

## 2026-11-15

- `/api/shortlist` endpoint; `analysis/` ignored by git.

## 2026-11-14

- CI/CD: GitHub Actions tests plus deploy over Tailscale with a forced-command SSH key;
  Dependabot bumps for `actions/checkout` (#1) and `actions/setup-python` (#2).
- Results page redesign: filters, chips, application tracking, dark mode.
- Search pagination ("See more jobs"), aggregator hiding, job ID validation, score versioning.
- Easy Apply vs external detection, closed-job handling, `scripts/backfill_apply_type.py`.
- `search_runs` tracking, scrape timestamps, applicant count qualifiers.
- Environment config centralized in `config/env.py` (`.env` support); UI text in English.
- Server-side pagination, filtering and sorting in the web app.

## Before 2026-11-14

Summarized from git history, not itemized.

- 2026-07: keywords for semi-senior roles.
- 2026-06: 7-day server-side date filter; one-time migration scripts archived.
- 2026-04: company blacklist, more filters, results sorted by date, LinkedIn job ID as the unique
  key, applicant count fix, datetime display fixes.
- 2026-03: company URL extraction.
- 2025-09 / 2026-02: initial scraper, paths fix.
