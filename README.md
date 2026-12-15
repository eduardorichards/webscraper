# LinkedIn Job Scraper

[![CI](https://github.com/eduardorichards/webscraper/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/eduardorichards/webscraper/actions/workflows/ci.yml)

A Python application that scrapes job listings from LinkedIn based on configurable search parameters and stores results in a SQLite database.

## Features

- Search LinkedIn jobs by keywords, location, experience level, and work mode (remote/on-site)
- Batch searching with multiple predefined search templates
- SQLite storage with automatic duplicate prevention
- Optional JSON export for individual searches
- Configurable time filters (24h, 1 week, 1 month)
- Detects the application type (LinkedIn Easy Apply vs external) of each job; the web UI
  shows it in an "Apply" column and can filter by it (Easy Apply / External / Unknown)
- Follows "See more jobs" result pages (up to `SEARCH_MAX_PAGES` per search)
- Web UI filters, on by default: "Hide aggregators" (job boards, talent marketplaces, mass
  reposters from `config/aggregators.json`) and "Hide above my level" (seniority above
  `TARGET_SENIORITY_LEVELS`). Aggregator jobs are not detail-scraped at all.
- Web UI results page: text search (title/company), employment type, score range, min match %,
  matched keywords, "Under 25 applicants", active filters as removable chips, expandable rows
  with seniority / employment type / industries / description excerpt, and dark mode (follows
  the OS setting). All filters are GET params, so any view can be bookmarked.
- Application tracking: mark a job as applied (date + optional notes) from the results page;
  the "Applied" filter (default "Hide applied") also covers postings with the same title and
  company
- Shortlist API (`GET /api/shortlist`): JSON list of the best recent jobs to apply to now
- Schedule run tracking (`/api/schedule-runs`, `/api/reviews`): a log of each scheduled
  application run with a checkpoint, and the outcome per reviewed job, so the next run only
  looks at what is new (`/api/shortlist?exclude_reviewed=1`)
- ATS sources: `python main.py --source ats` reads the public Greenhouse, Lever and Ashby job
  boards of the companies in `config/companies.json`, keeps postings open to Argentina /
  LATAM, and stores and scores them in the same database (web UI "Source" column and filter)
- Scores record the keyword config they were computed with (`scoring_version`);
  `scripts/rescore_jobs.py` re-scores stored jobs without re-fetching

## Installation

1. Clone the repository
2. Install dependencies:
```bash
pip install -r requirements.txt
```
3. Optionally copy `.env.example` to `.env` and adjust (see [Environment configuration](#environment-configuration))

## Usage

### Run batch search (all templates)
```bash
python main.py
```

This executes all search templates defined in `config/settings.py` and saves results to the SQLite database.

### Collect from company job boards (Greenhouse / Lever / Ashby)
```bash
python main.py --source ats
```

Reads only the ATS boards listed in `config/companies.json` (no LinkedIn requests): one
request per company, 1–2 s apart (`ATS_MIN_DELAY` / `ATS_MAX_DELAY`). Each posting goes
through the location filter (`utils/location_filter.py`): it's kept if any of its locations
mentions Argentina, Buenos Aires, LATAM, Latin America, South America, Americas, AMER,
Anywhere, Worldwide or Global, or if it's a bare "Remote" whose description isn't US-only;
everything else is dropped and not stored. Kept postings not stored yet get a `job_searches`
row (`source`, `job_url`) and are scored right away from the board's description
(`apply_type` `external`, `posted_at` from the board), so they show up in the web UI with the
usual filters. Each company gets a `search_runs` row (`ats:<ats>:<slug>`) and its
`companies.last_checked_at` / `last_job_count` are updated, also on errors (404, timeout),
which are logged and skipped. To add a company, add `{"name", "ats", "slug"}` to
`config/companies.json`; set `"active": false` to pause one.

Without `--source` (or with `--source linkedin`) `main.py` runs the LinkedIn pipeline as before.

### Scheduling (cron)

`run_scraper.sh` is the cron wrapper: it loads `.env`, activates the virtualenv, takes a PID
lock (`$LOG_DIR/scraper.lock`), runs `main.py` with the arguments it was given, and appends
everything to `$LOG_DIR/cron.log`.

```bash
crontab -e
# LinkedIn searches, every hour:
0 * * * * /home/edu/job-scraper/run_scraper.sh --phase search
# Detail fetches + scoring of the jobs the searches found, every 15 minutes:
*/15 * * * * /home/edu/job-scraper/run_scraper.sh --phase analyze
# ATS boards (Greenhouse / Lever / Ashby), once a day:
45 6 * * * /home/edu/job-scraper/run_scraper.sh --source ats
# Outage alert: Telegram message if no LinkedIn search finished ok for 3 h (see below):
*/30 * * * * cd /home/edu/job-scraper/current && venv/bin/python -m scripts.check_health >> data/logs/health.log 2>&1
```

**Outage alert.** `scripts/check_health.py` reads `search_runs` (read-only) and sends a Telegram
message when no LinkedIn search has finished `ok` for `HEALTH_MAX_HOURS` (ATS runs don't count),
a reminder every `HEALTH_REMIND_HOURS` while it lasts, and a "recovered" message. It uses the
same `.deploy-notify` as the deploy (see "Deploy notifications"), keeps its state in
`LOG_DIR/health.state`, and says nothing while a deploy is pending. Try it with
`venv/bin/python -m scripts.check_health --dry-run`.

**Why two LinkedIn lines.** The detail pages are slow (LinkedIn answers HTTP 429 on many of
them and each costs a 60 s wait), so the analysis of a busy hour can last hours. In one run
that blocked the next searches. `--phase search` and `--phase analyze` run separately, each with
its own lock (`scraper.lock` for searches and ATS, `analysis.lock` for the analysis): a slow
analysis never makes a search skip, and an analysis pass that is still running makes the next
one skip. A pass stops before its next job after `ANALYSIS_MAX_MINUTES` (default 45) and the
next pass continues. It also stops before its next job when a deploy is pending, so a deploy
waits for one job (seconds to a few minutes) and not for the whole budget, and fewer hourly
searches are skipped around a merge. A bare `run_scraper.sh` (no
arguments) still does both in one run, with no time limit, as before.

The log lines include the arguments (`Starting scraper run (--source ats)` / `Scraper run
finished (--source ats)`). Searches and ATS runs share `scraper.lock`, so they never write to
the database at the same time: a run that starts while another one holds the lock logs `Scraper
already running (PID …), skipping run (…)` and exits. Keep the ATS run away from `:00`, when
the hourly LinkedIn run starts; a skipped ATS run only happens again the next day.

### Catch-up window

Each LinkedIn search template looks back `time_posted` (2 h) and runs hourly. When runs are skipped
(a deploy) or fail (a 429 block), that one-hour overlap is not enough. Before searching,
`multiple_search()` reads when each template's last ok run started and widens its window to
`time since that run + 1 h`, up to `SEARCH_CATCHUP_MAX_HOURS` (12; `0` turns it off). With the
normal cadence nothing changes; after two skipped runs the window is about 4 h. A widened window
is logged as `Catch-up window of N h for '<template>'`. The postings it brings add detail requests
and may hit the page limit more often (`scripts/search_coverage.py`). Needs LinkedIn to take any
`f_TPR=r<seconds>` (checked 2026-12-15: 10800 and 14400 gave more results than 3600).

### Run a single custom search
```python
from scraper import JobScraper, SearchConfig

config = SearchConfig(
    keywords="python developer",
    location="Argentina",
    experience_levels=[1, 2],  # 1=Internship, 2=Entry level
    remote=True,
    time_posted="24",  # Last 24 hours
    max_results=50
)

scraper = JobScraper()
jobs = scraper.search_jobs(config, save_results=True)

for job in jobs:
    print(f"{job.title} at {job.company}")
```

## Configuration

### Environment configuration

Environment-specific settings are read from environment variables, or from a `.env` file in
the project root (see `.env.example`). Without a `.env`, the defaults below apply.

| Variable | Default | Description |
|---|---|---|
| `PORT` | `5000` | Web app port (1–65535) |
| `HOST` | `0.0.0.0` | Web app bind address |
| `FLASK_DEBUG` | `false` | Flask debug mode; refused unless `HOST` is `127.0.0.1`, `localhost` or `::1` |
| `DEFAULT_PER_PAGE` | `50` | Default page size; one of 25, 50, 100, 200 |
| `DB_PATH` | `data/database/jobs_master.db` | SQLite database file |
| `LOG_DIR` | `data/logs` | Directory for `scraper.log`, `cron.log`, `scraper.lock` |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` |
| `SCRAPE_MIN_DELAY` / `SCRAPE_MAX_DELAY` | `2` / `4` | Random delay (s) between job detail requests |
| `BATCH_SIZE` | `50` | Detail requests per batch before pausing |
| `BATCH_PAUSE` | `30` | Pause (s) between batches |
| `RETRY_DELAY` | `60` | Wait (s) before retrying after HTTP 429 |
| `MAX_RETRIES` | `3` | Max retries per job on HTTP 429 |
| `SEARCH_MIN_DELAY` / `SEARCH_MAX_DELAY` | `2` / `4` | Random delay (s) between search templates and between result pages |
| `SEARCH_CATCHUP_MAX_HOURS` | `12` | Largest look-back (h) of a search after skipped or failed runs; `0` = always its own window (see "Catch-up window") |
| `SEARCH_MAX_PAGES` | `4` | Result pages per search template (1–100): first page + "See more jobs" pages |
| `ATS_MIN_DELAY` / `ATS_MAX_DELAY` | `1` / `2` | Random delay (s) between companies with `--source ats` |
| `ANALYSIS_MAX_MINUTES` | `45` | Time budget (min, 0 = no limit) of one `--phase analyze` pass; the rest waits for the next pass |
| `HEALTH_MAX_HOURS` / `HEALTH_REMIND_HOURS` | `3` / `24` | Outage alert (`scripts/check_health.py`): hours without a finished search before the alert (≥ 0.5), and between reminders (≥ 1) |

Relative `DB_PATH` / `LOG_DIR` resolve from the project root. Empty or unset variables use
the default; invalid values raise `ConfigError` at startup. Real environment variables take
precedence over `.env`. `.env` is read by python-dotenv, bash `source` (`run_scraper.sh`) and
systemd `EnvironmentFile`, so keep it to plain `KEY=value` lines: no quotes, no inline comments,
no `export`, no `$VAR` or `~`.

Search templates, experience levels, target seniority levels, keywords, the aggregator list
and the ATS company list are domain config and stay in `config/`.

### Pagination

The search page shows up to 60 jobs. When it's full, the scraper requests the next pages from
LinkedIn's guest "See more jobs" endpoint
(`jobs-guest/jobs/api/seeMoreJobPostings/search?<same params>&start=<jobs so far>`, 10 jobs per
page), with the `SEARCH_*_DELAY` delay before each page and the same 429 retries as detail
pages (`RETRY_DELAY`, `MAX_RETRIES`). It stops at a short page, a page with only already-seen
jobs, the template's `max_results`, or `SEARCH_MAX_PAGES`. Each page is saved as it arrives.
`search_runs.pages_fetched` and `hit_page_limit` (1 = stopped at `SEARCH_MAX_PAGES` with more
results left; a warning is logged) record what happened.

**How much does the page limit leave out?** Every search run records whether it stopped at
`SEARCH_MAX_PAGES` with the last page still full. Read-only report per search over the last days:

```bash
venv/bin/python -m scripts.search_coverage            # last 7 days
venv/bin/python -m scripts.search_coverage --days 30
```

It shows runs, how many stopped at the limit (and the share), the average and maximum jobs found, the
average new jobs and pages, and a lower bound of the jobs left out (one more page of 10 per run at
the limit; the real number is higher). Searches at the limit in 25% or more of their runs are
flagged `*`: for those, raise `SEARCH_MAX_PAGES` in `.env` (read at every run, no restart). Each extra
page costs one more request per search and run, plus one detail request per new job.


### Seniority ("Hide above my level")

LinkedIn no longer enforces the experience-level search filter (`f_E`), so many results are
Mid-Senior. `TARGET_SENIORITY_LEVELS` in `config/settings.py` (default: Internship, Entry level,
Associate, Mid-Senior level) sets your levels; the searches request the same levels (`f_E` 1-4).
The web UI hides jobs whose `seniority_level` ranks above the highest of them (Internship <
Entry level < Associate < Mid-Senior level < Director < Executive), and jobs whose title names
a higher level (Senior, Lead, ...). Jobs with no seniority or "Not Applicable" are always shown. Nothing is deleted.

### Aggregators

`config/aggregators.json` lists companies that aren't the actual employer (job boards and
feeds, AI-training/talent marketplaces, mass multi-country reposters), each with a `category`
and `reason`. It's synced into the `aggregator_companies` table by `migrate()` (run by every deploy;
added, updated and removed to match the file). Their jobs:
- are hidden by the web UI's "Hide aggregators" filter (on by default), and
- are not detail-scraped: the search hit is stored, but the job page is never fetched, so
  they have no `job_posts` row and don't appear in the UI even with the filter off.
  Each analysis logs `Skipped N detail fetches for aggregator companies`.

This list is separate from the manual blacklist (`blacklisted_companies`, managed in the UI).

### Search Templates

Edit `config/settings.py` to modify or add search templates:

```python
SEARCH_TEMPLATES = [
    {
        "name": "Python Developer Argentina",
        "keywords": "Python Developer",
        "location": "Argentina",
        "experience_levels": [1, 2],
        "remote": True,
        "time_posted": "24",
        "max_results": 100
    },
    # Add more templates...
]
```

### Experience Levels

| Code | Level |
|------|-------|
| 1 | Internship |
| 2 | Entry level |
| 3 | Associate |
| 4 | Mid-Senior level |
| 5 | Director |
| 6 | Executive |

### Time Filters

| Value | Period |
|-------|--------|
| `"24"` | Last 24 hours |
| `"1w"` | Last week |
| `"1m"` | Last month |

## Project Structure

```
Job Scraper/
├── main.py                 # Entry point: search + analysis (--source ats, --phase search|analyze)
├── web_app.py              # Flask web interface and JSON APIs
├── templates/              # Web UI templates
├── run_scraper.sh          # Cron wrapper (locks, virtualenv, logging)
├── deploy.sh               # Server-side deploy (forced SSH command from CI)
├── CHANGELOG.md            # What changed, newest first
├── config/
│   ├── env.py              # Environment config (env vars / .env)
│   ├── settings.py         # Search templates and settings
│   ├── keyword_settings.py # Keywords and weights
│   ├── aggregators.json    # Aggregator companies (category, reason)
│   └── companies.json      # ATS boards (Greenhouse / Lever / Ashby)
├── scraper/
│   ├── models/             # Data models (Job, SearchConfig, KeywordConfig, MatchResult)
│   ├── core/               # Scraper, URL builder, detail scraper, keyword matcher
│   ├── extractors/         # LinkedIn HTML parser
│   ├── analyzers/          # Keyword matching and scoring
│   └── sources/            # ATS clients and collector
├── scripts/                # Backfills, rescore, migrate, backup, search coverage, profiling
├── utils/                  # SQLite storage, migrations, summary cache, helpers
├── tests/                  # Unit tests (python -m unittest discover -s tests -t .)
└── data/
    ├── database/           # SQLite database location
    └── logs/               # scraper.log, cron.log, locks, deploy state
```

## Database

Jobs are stored in SQLite at `data/database/jobs_master.db` (`DB_PATH`). The schema is
versioned (`schema_migrations`) and migrated by `python -m scripts.migrate`, which every deploy
runs (see "Database migrations"). `SQLiteStorage()` only checks the version: an empty database
is migrated on the spot, an outdated one is refused. Migrations add tables and columns in place,
keep existing data, and running them again does nothing.

All timestamps are UTC ISO-8601 text with seconds and a `Z` suffix, e.g. `2026-10-07T22:11:34Z`
(except `applications.applied_on`, a plain `YYYY-MM-DD` date picked by the user).

| Table | One row per | Main columns |
|-------|-------------|--------------|
| `search_runs` | search template execution | `template_name`, `keywords`, `location`, `started_at`, `finished_at`, `jobs_found`, `new_jobs`, `status` (`ok` / `error`), `error`, `pages_fetched`, `hit_page_limit` |
| `job_searches` | search result (a job found by a search; the same job can appear many times) | `linkedin_job_id`, `title`, `company`, `location`, `company_url`, `search_*`, `scraped_at`, `search_run_id`, `source`, `job_url` |
| `job_posts` | job (details from the job page + keyword analysis) | `linkedin_job_id` (unique), `description`, `applicant_count`, `applicant_count_qualifier`, `apply_type`, `apply_url`, `seniority_level`, `date_time`, `posted_at`, `scraped_at`, `weighted_score`, `matched_keywords`, `scoring_version`, ... |
| `job_summary_cache` | job shown by the list (derived: rebuilt from `job_posts` + `job_searches` at every deploy and kept current by the writers) | the columns of the `job_summary` views, plus `group_rank` and `title_above` |
| `blacklisted_companies` | company hidden in the web UI | `company`, `added_at` |
| `aggregator_companies` | aggregator company (synced from `config/aggregators.json`) | `company`, `category`, `reason` |
| `applications` | job I applied to (managed in the UI) | `linkedin_job_id` (primary key), `applied_on`, `notes`, `created_at`, `updated_at` |
| `companies` | company whose ATS board is read (synced from `config/companies.json`) | `name`, `ats`, `slug`, `active`, `last_checked_at`, `last_job_count`, ... |

- `linkedin_job_id` is the job key for every source: the numeric LinkedIn ID, or
  `greenhouse:<slug>:<id>` / `lever:<slug>:<id>` / `ashby:<slug>:<id>` for ATS jobs
  (helpers in `utils/job_keys.py`). `job_searches.source` is NULL for LinkedIn.
- The job list and `/api/shortlist` read `job_summary_cache`, a table with the rows of the
  deduplicated `job_summary_unique` view (at most 2 per title and company, lowest applicant count
  first) precomputed and indexed: the view recomputes the whole history on every query (~0.45 s on
  100k jobs, twice per page). The deploy rebuilds it and the writers keep it current; see
  `utils/summary_cache.py`. Time the page with `python -m scripts.profile_web` (read-only).
- The `job_summary` views show `COALESCE(posted_at, date_time)` as `date_time`: the posting
  date for ATS jobs, the analysis time for LinkedIn jobs.
- `search_runs.new_jobs` counts jobs whose `linkedin_job_id` was not in `job_searches` before
  that run. A run with `status` NULL was interrupted before finishing.
- `scraped_at` is NULL on rows saved before it was introduced; it is not backfilled.
- `applicant_count_qualifier`: LinkedIn shows bounds instead of exact counts to logged-out
  visitors. `"Be among the first 25 applicants"` is stored as `25` / `under` (fewer than 25),
  `"Over 200 applicants"` as `200` / `over`, and an exact `"87 applicants"` as `87` / NULL.
  Historical rows with `applicant_count = 25` and no qualifier most likely mean "under 25".
- `apply_type`: `easy_apply`, `external`, or NULL (unknown: job closed, fetch failed, no
  marker on the page, or analyzed before this column existed; existing rows are not
  backfilled; see "Backfill apply_type" below). `apply_url` is meant for the external target, but logged-out job pages don't
  expose it, so it is currently always NULL and the UI shows "External" without a link.
- `linkedin_job_id` is taken from the card's `data-entity-urn` (or the end of the
  `/jobs/view/` URL) and must be exactly 10 digits; other cards are skipped and logged. Older
  rows may contain junk IDs (shorter, or numbers taken from titles); they are kept.
- `job_function` is NULL since ~2026-10-01: LinkedIn removed "Job function" from logged-out
  job pages (they now list only seniority, employment type and industries).
- `search_runs.pages_fetched` / `hit_page_limit` and `job_posts.scoring_version` are NULL on
  rows written before they existed.
- Closed jobs: LinkedIn redirects an expired job page to a search page
  (`trk=expired_jd_redirect`). The analysis then saves the job like a failed fetch (no
  description, `scraped_at` NULL, `apply_type` NULL) so it isn't analyzed again.

Recent search runs:
```sql
SELECT template_name, started_at, jobs_found, new_jobs, pages_fetched, hit_page_limit,
       status, error
FROM search_runs ORDER BY id DESC LIMIT 24;
```

## Querying Results

```python
from utils.sqlite_storage import SQLiteStorage

storage = SQLiteStorage()
stats = storage.get_stats()

print(f"Total jobs: {stats['total_jobs']}")
print(f"Unique companies: {stats['unique_companies']}")
print(f"Unique locations: {stats['unique_locations']}")
```

## Shortlist API

`GET /api/shortlist` returns the best jobs to apply to right now, as JSON, ordered by
`weighted_score` (highest first).

| Param | Default | Accepted values |
|---|---|---|
| `since` | `2h` | `<N>h` or `<N>d` (1h to 365d): `date_time` (when the job was analyzed) within that window |
| `min_score` | `29` | number >= 0 |
| `limit` | `10` | integer 1–100 |
| `apply` | `external` | `external`, `easy_apply` or `all` (`all` includes unknown apply type) |
| `exclude_reviewed` | `0` | `1`/`true` hides jobs already reviewed by a scheduled run (see below); `partial` and `unprocessed` ones stay |

Empty or missing params use the default. Any invalid value returns **400** with every bad
param listed: `{"error": "invalid parameters", "invalid": {"limit": "..."}}`.

Always applied (not configurable): hide blacklisted companies, hide aggregators, hide jobs
above my level, and hide applied jobs, including postings with the same title and company as
an applied job. Reads the same deduplicated rows as the web UI (`job_summary_cache`).

```bash
curl 'http://localhost:5000/api/shortlist?since=6h&min_score=30&limit=5'
```

```json
{
  "params": {"since": "6h", "min_score": 30.0, "limit": 5, "apply": "external",
             "exclude_reviewed": false},
  "total": 12,
  "count": 5,
  "jobs": [{
    "linkedin_job_id": "4123456789",
    "title": "Junior Python Developer",
    "company": "Acme",
    "location": "Buenos Aires, Argentina",
    "date_time": "2026-11-14T10:00:00Z",
    "weighted_score": 42.0,
    "match_percentage": 30.0,
    "matched_keywords": ["Python", "Django"],
    "seniority_level": "Entry level",
    "employment_type": "Full-time",
    "apply_type": "external",
    "applicant_count": 25,
    "applicant_count_qualifier": "under",
    "source": "linkedin",
    "job_url": "https://www.linkedin.com/jobs/view/4123456789/"
  }]
}
```

- `total` counts all matches before `limit`; `count` is the number of jobs returned.
- `source` is `linkedin`, `greenhouse`, `lever` or `ashby`; `job_url` is the LinkedIn job page
  or the posting URL on the ATS board. ATS jobs are `apply_type` `external` and have no
  applicant count.
- `applicant_count_qualifier` is `under`, `over` or `null` (exact). A historical `25` with a
  `null` qualifier most likely means "under 25".

## Schedule run tracking

A scheduled application run starts from a fresh session every time, so what it already did is
stored here: a log of runs (`schedule_runs`) and the latest outcome per job (`job_reviews`).

```bash
# 1. Start: returns the run id, the checkpoint (window_from) and a `since` for the shortlist
curl -X POST localhost:5000/api/schedule-runs -H 'Content-Type: application/json' -d '{}'
# 2. Fetch only what hasn't been reviewed
curl 'localhost:5000/api/shortlist?since=7h&exclude_reviewed=1'
# 3. Record each job (status: ready, partial, skipped, blocked or unprocessed)
curl -X POST localhost:5000/api/reviews -H 'Content-Type: application/json' \
  -d '{"linkedin_job_id": "4123456789", "status": "skipped", "reason": "aggregator", "run_id": 1}'
# 4. Close the run (completed, interrupted or failed)
curl -X POST localhost:5000/api/schedule-runs/1/finish -H 'Content-Type: application/json' \
  -d '{"status": "completed", "summary": "3 ready, 5 skipped"}'
# History, newest first, with the job count per status
curl 'localhost:5000/api/schedule-runs?limit=5'
```

- The checkpoint (`window_from`) is the start of the last *completed* run; interrupted or failed
  runs don't move it. A run still `running` when the next one starts is closed as `interrupted`.
- `exclude_reviewed=1` hides `ready`, `skipped` and `blocked` jobs and keeps `partial` and
  `unprocessed` ones, so unfinished work comes back first. `DELETE /api/reviews` with
  `{"linkedin_job_id": ...}` reopens a job.
- ATS jobs are dated by their posting date, so for them combine `exclude_reviewed=1` with a
  wide `since` (e.g. `30d`) instead of relying on the checkpoint window.

## Keyword Analysis

Analyze stored jobs for keyword matches and rank by relevance:

```bash
# Edit main.py to call analyze_keywords() instead of multiple_search()
python main.py
```

Configure keywords in `config/keyword_settings.py`:
```python
DEFAULT_KEYWORDS = ["Python", "Java", "Docker", ...]
WEIGHTED_KEYWORDS = {"Python": 2.0, "Java": 2.5, ...}
```

Each score stores `scoring_version`, a 12-character hash of the keyword list, their weights,
case sensitivity and a scorer version (`SCORER_VERSION` in `scraper/models/keyword_config.py`,
bumped when the matching logic changes). Scores with different versions aren't comparable.
Failed or closed fetches have no version.

### Re-score stored jobs

After changing keywords or weights, re-score stored descriptions (no requests to LinkedIn):
```bash
python -m scripts.rescore_jobs --dry-run   # how many rows would change
python -m scripts.rescore_jobs             # rows with an old or NULL scoring_version
python -m scripts.rescore_jobs --all       # every row with a description
```
It updates only `total_matches`, `weighted_score`, `matched_keywords`, `match_percentage` and
`scoring_version`, in batches of 500, and skips rows without a description. Re-running it is a
no-op. ~100k rows take about 2–3 minutes.

## Backfill searches (deep run)

The hourly run looks at the last 2 hours and at most `SEARCH_MAX_PAGES` (4) pages per search.
After the scraper was down, or after adding a search template, run the same templates over a longer
window and many more pages, then the keyword analysis of what is new. It takes hours (up to
templates × pages search requests, then one detail request per new job, with the usual delays):

```bash
venv/bin/python -m scripts.backfill_search --dry-run        # what it would do; no lock, no requests
nohup venv/bin/python -m scripts.backfill_search > ~/backfill.log 2>&1 &
venv/bin/python -m scripts.backfill_search --since 1m --max-pages 60 --max-results 800
```

| Option | Default | Meaning |
|---|---|---|
| `--since` | `1w` | time window of every search: `1h`, `2h`, `24`, `1w`, `1m` |
| `--max-pages` | `45` | result pages per search (1-100; the hourly run uses `SEARCH_MAX_PAGES`) |
| `--max-results` | `500` | results per search |
| `--no-wait` | off | exit 1 instead of waiting for the lock or a deploy |
| `--poll` | `60` | seconds between checks while waiting |
| `--dry-run` | off | print the plan only |

It holds the scraper lock (`LOG_DIR/scraper.lock`) for the whole run, so cron runs skip meanwhile.
It does not start while another scraper run, backfill or migration holds the lock, **or while a
deploy is waiting** (`deploy.pending`): it waits (logging why, once per change), and the deploy goes
first. A deploy that arrives while it runs waits for it: it never forces, and it notifies after 36 h
(`DEPLOY_WAIT_TIMEOUT`), which a ~18 h backfill doesn't reach. The lock is released on exit, Ctrl-C,
SIGTERM and failures, and only if it is still ours. Delays are the normal ones (`SEARCH_*_DELAY`,
`SCRAPE_*_DELAY`, batches, 429 waits): nothing here shortens them. On the server, in releases mode,
run it from `current/` (`cd /home/edu/job-scraper/current && venv/bin/python -m scripts.backfill_search`).
This replaces the hand-made `~/backfill.sh` (which exported `SEARCH_MAX_PAGES=45`, polled the
lock and removed it on exit even when it wasn't its own).

## Backfill apply_type (one-off)
`scripts/backfill_apply_type.py` re-fetches the job page of recently analyzed rows with
`apply_type IS NULL` and sets only `apply_type` / `apply_url` (never description, scores or
other columns). It sends requests to LinkedIn: run it sparingly.
```bash
python -m scripts.backfill_apply_type --dry-run                # list what would be fetched
python -m scripts.backfill_apply_type                          # last 3 days, up to 300 jobs
python -m scripts.backfill_apply_type --since 12h --min-score 5 --limit 50
```
- Selection: `apply_type IS NULL`, `date_time` within `--since` (`<N>d` / `<N>h`, default
  `3d`), `weighted_score >= --min-score` (default 0), numeric IDs of at least 10 digits,
  newest first, at most `--limit` (default 300).
- Uses `DetailScraper` as is (headers, delays, batch pauses, 429 retries). Each update is
  written immediately with `WHERE apply_type IS NULL`, so it never overwrites a value.
- Closed jobs, pages without a marker and failed fetches stay NULL, so every run re-fetches
  them (bounded by `--since` / `--limit`).
- Stops after 5 consecutive failed fetches (exit 1): `DetailScraper` doesn't wait after
  non-429 errors, so a block would otherwise mean back-to-back requests.
- Lock: takes `LOG_DIR/scraper.lock` with `run_scraper.sh`'s PID format. If a live process
  holds it, it exits 1 with a message; a stale lock is replaced. While the backfill runs,
  the hourly cron run skips (300 jobs ≈ 20 min). `--dry-run` doesn't take the lock.
- Logs progress to `scraper.log` + stdout and ends with
  `Summary: easy_apply=… / external=… / closed=… / unknown=… / errors=…`.

## Title filter (analysis queue)

The analysis fetches one page per job and most of the time goes into waiting out HTTP 429s, so it
looks at each queued job's **title** first and skips the ones that are out of scope (sales,
marketing, admin, finance, HR, Lead / Manager / Gerente, ...). No request is needed for that. The
words are in `config/title_filter.json` (`always_skip`, `never_skip`); for everything else a small
model trained on the jobs already analyzed (`config/title_model.json`) scores the title. The rest
are analyzed likeliest first. Skipped jobs are listed in `skipped_jobs` with the reason.

```bash
python -m scripts.skip_jobs --list --like 'title filter%'    # what was skipped
python -m scripts.train_title_filter --dry-run               # retrain report, writes nothing
python -m scripts.train_title_filter                         # retrain config/title_model.json
```
`TITLE_FILTER=false` in `.env` turns it off; `TITLE_FILTER_MIN_SCORE` overrides the threshold.
Edit the word lists and the next pass uses them. Retrain by hand when the keywords or interests change.

## Skip jobs (take them out of the analysis queue)

The analysis fetches one page per job, and most of the time goes into waiting out HTTP 429s, so
jobs that will never matter (sales, marketing, admin...) only slow down the ones that do.
`scripts/skip_jobs.py` takes a list of jobs out of the queue; they are never fetched and have no
`job_posts` row (they don't show in the web UI).

```bash
python -m scripts.skip_jobs jobs.tsv --dry-run     # count what would change
python -m scripts.skip_jobs jobs.tsv               # skip them
python -m scripts.skip_jobs jobs.tsv --undo        # put them back in the queue
```
`jobs.tsv` has one job per line: `id <TAB> title <TAB> company <TAB> reason` (only the id is
required; pass `--reason` for lines without one). The reason and the title are stored in
`skipped_jobs`, so the list can be reviewed later. A quick write with no lock; the schema
migration (the deploy) must have run first.

## Export to CSV

Export analyzed jobs to CSV (deduplicated - removes duplicate remote postings):

```bash
python3 -c "from utils.sqlite_storage import SQLiteStorage; SQLiteStorage().export_job_summary_csv()"
```

Creates `data/job_summary_unique.csv` with columns:
- job_role, company, url, location, remote
- applicant_count, seniority_level
- total_matches, weighted_score, match_percentage

## SQL Views

Query directly in any SQLite tool:
```sql
SELECT * FROM job_summary_unique;  -- Deduplicated results
SELECT * FROM job_summary;          -- All results
```

## CI/CD

GitHub Actions (`.github/workflows/ci.yml`) runs on every pull request and every push to `main`:

1. **test**: installs `requirements.txt` on Python 3.8 (the server's version) and runs
   `python -m unittest discover -s tests -t .`. Tests use temporary databases, never the real one.
2. **deploy** (pushes to `main` only, after tests pass, in the `production` environment):
   - The runner joins the tailnet as an **ephemeral Tailscale node** tagged `tag:ci`, using an
     OAuth client. The server is not exposed to the internet.
   - It opens an SSH connection with a dedicated deploy key and sends no command. The server's
     `authorized_keys` **forces** that key to run `deploy.sh`, so the key cannot do anything else.
   - **`deploy.sh`** returns at once: it queues the deploy and reports its status (see
     "Deploy queue" below). The workflow asks again every 30 s for up to 8 minutes. If the deploy
     is still queued by then (a scraper run is in progress), the step ends with a warning and
     the deploy continues on the server by itself.

### How a deploy works, end to end

```
PR merged to main
  └─ CI: test (Python 3.8) ── deploy job: Tailscale + SSH (forced command: deploy.sh)
       └─ deploy.sh (queue, returns at once; CI polls it)  ──►  detached worker on the server:
            1. waits for the scraper lock (hours if needed; never forces), cron/backfill skip meanwhile
            2. builds releases/<hash> (git archive + shared venv)            [Release directories]
            3. backs up the database (SQLite backup API)                     [Database backups]
            4. applies pending schema migrations                             [Database migrations]
            5. repoints `current`, restarts job-scraper-web, /healthz + /    [Health check]
            6. failed? points `current` back at the previous release         [Rollback]
            7. Telegram message: ✅ deployed / ❌ rolled back / 🚨 down / ⏳ waiting [Notifications]
```

Everything after the SSH call happens on the server, so a long scraper run never times out CI.
See the sections below for each step, "If something goes wrong" for the manual operations, and
"Branch protection" for who can trigger all this.

Deploys never overlap (concurrency group `deploy`, queued rather than cancelled). Pull requests,
including those from forks, only run tests and get no secrets. Actions are pinned to commit
SHAs, and Dependabot (`.github/dependabot.yml`) proposes updates weekly.

### Deploy queue

Scraper runs can last hours (rate limits, backfills), far longer than a CI job, so the waiting
happens on the server. Every call of `deploy.sh` means "make sure `origin/main` is deployed" and
is idempotent; its exit code is the status:

| Exit code | Meaning |
|---|---|
| 0 | Deployed (or already up to date); prints `Deployed <hash>` |
| 10 | Queued or running; prints `DEPLOY_STATE=pending\|running ...` |
| 1 | The deploy of this commit failed; prints the end of `deploy.log`. It is not retried until `main` moves |

When there is something to deploy, `deploy.sh` starts a detached worker (`deploy.sh --worker`,
only ever started by the script itself; the forced command takes no arguments). The worker:

1. writes `LOG_DIR/deploy.pending` (`<worker pid> <timestamp>`): while it exists and its PID is
   alive, `run_scraper.sh` and `scripts/backfill_apply_type.py` skip with a clear message;
2. waits for `scraper.lock` (a running cron run or backfill) to be released, then takes it itself;
3. runs `git pull --ff-only` and installs dependencies if `requirements.txt` changed;
4. backs up the database (see "Database backups"), applies pending schema migrations (see
   "Database migrations"), then restarts `job-scraper-web` and health-checks it (see "Health
   check and rollback");
5. releases the lock and removes `deploy.pending` (also when the deploy fails, so cron resumes).

The worker **never forces**: it waits as long as the scraper runs. After `DEPLOY_WAIT_TIMEOUT`
(default 129600 s = 36 h, longer than a backfill) it logs and notifies once, and keeps waiting.
Optional overrides, read from the environment of the process: `DEPLOY_WAIT_TIMEOUT`,
`DEPLOY_WAIT_POLL` (30 s), `DEPLOY_HEALTH_INTERVAL` (2 s), `DEPLOY_HEALTH_RETRIES` (10),
`DEPLOY_HEALTH_TIMEOUT` (30 s, `/healthz`), `DEPLOY_HEALTH_PAGE_TIMEOUT` (60 s, `/`),
`DEPLOY_KEEP_RELEASES` (5), `DEPLOY_PYTHON` (`python3`, builds the virtualenvs).

State and logs are in `LOG_DIR` (default `data/logs`): `deploy.state`, `deploy.pending`,
`deploy.worker.pid`, `deploy.log`. Useful commands on the server:

```bash
cat data/logs/deploy.state        # state=pending|running|deployed|failed, target, message
tail -f data/logs/deploy.log
rm data/logs/deploy.state         # forget a failed deploy so the next call retries it
```

If the server reboots or the worker is killed while waiting, `deploy.pending` becomes stale
(its PID is gone): cron removes it and resumes, and the next `deploy.sh` call (the next push, or
`./deploy.sh` by hand) queues the deploy again.

### Deploy notifications (Telegram)

`deploy.sh` can message a Telegram chat about deploys (a free bot, nothing to host). It sends:

| Message | When |
|---|---|
| `✅ Deployed <hash>: <commit subject>` | the deploy finished and passed the health check |
| `❌ Deploy of <hash> failed; rolled back to <hash>, healthy. <subject>` | it failed and the previous release is running again |
| `🚨 Deploy of <hash> failed; ... NOT healthy` | it failed **and** the web app is down after the rollback: look at it now |
| `⏳ Deploy of <hash> is still pending after 36h...` | a scraper run or backfill has held the lock longer than `DEPLOY_WAIT_TIMEOUT` (sent once; the deploy keeps waiting and never forces) |

Messages start with the server's hostname. A failed notification (no network, wrong token) is
logged in `deploy.log` and never fails a deploy. Without the settings file nothing is sent (the
events are still logged).

**Setup (once):**

1. In Telegram, talk to **@BotFather**: `/newbot`, pick a name and a username. It gives you a
   token like `123456:ABC-DEF...`. Treat it as a password.
2. Open a chat with your new bot and send it any message (for a group: add the bot to the group
   and write there).
3. On the server, find the chat id without leaving the token in your shell history or in `ps`:
   ```bash
   read -rsp "Bot token: " TOKEN; echo
   printf 'url = "https://api.telegram.org/bot%s/getUpdates"\n' "$TOKEN" | curl -s -K - | grep -o '"chat":{"id":-\?[0-9]*'
   ```
   The number after `"id":` is the chat id (negative for groups).
4. Save the settings next to the checkout (not in git, readable only by you):
   ```bash
   umask 077
   printf 'TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=%s\n' "$TOKEN" "<chat id>" > /home/edu/job-scraper/.deploy-notify
   unset TOKEN
   ```
5. Check it: `cd /home/edu/job-scraper && ./deploy.sh --notify-test` should send a test message.

Plain `KEY=value` lines, no quotes. To stop the messages, delete the file; to rotate the token,
`/revoke` it in BotFather and edit the file. `DEPLOY_NOTIFY_FILE` / `DEPLOY_NOTIFY_URL` override
the file path and the API base URL (used by the tests).

### Release directories

With `/home/edu/job-scraper/.releases-enabled` present, each deploy builds a self-contained
release instead of pulling in place:

```
/home/edu/job-scraper/            # BASE: shared state, the git checkout, deploy.sh
├── data/  .env                   # shared by every release (database, logs, backups)
├── releases/<12-char hash>/      # git archive of one commit + symlinks: data, .env, venv
├── venvs/<hash of requirements>/ # one virtualenv per requirements.txt, shared by releases
└── current -> releases/<hash>    # the live release (atomic symlink)
```

`current` is what cron (`current/run_scraper.sh`) and systemd (`current/venv/bin/python
web_app.py`, `WorkingDirectory=current`) use. A deploy: builds the release (and its virtualenv if
`requirements.txt` changed), backs up the database **from the new release, before anything is
switched**, repoints `current` in one rename, restarts and health-checks. If the checks fail,
`current` is pointed back at the previous release and the web app restarted. The newest
`DEPLOY_KEEP_RELEASES` (5) releases that were live, and the live one, are kept; failed or unfinished
builds and unused virtualenvs are removed after a successful deploy. `run_scraper.sh` resolves
`current` to the real release directory at start, so a run never changes code halfway.

The checkout in BASE is fast-forwarded to `main` after each successful deploy: that is how
`deploy.sh` (the SSH forced command, same path as before) updates itself. Without
`.releases-enabled` the deploy works in place as before (`git pull` in BASE, `venv/`), so this
can be merged before the server is switched.

**Switching the server to releases (once).** Deploys keep working in place until step 5:

1. `cd /home/edu/job-scraper && ./deploy.sh --bootstrap` builds the first release from the
   checkout's HEAD (takes a minute: it creates the virtualenv) and points `current` at it.
2. Crontab: change both lines to `/home/edu/job-scraper/current/run_scraper.sh`.
3. systemd: `sudo cp /home/edu/job-scraper/current/job-scraper-web.service /etc/systemd/system/
   && sudo systemctl daemon-reload && sudo systemctl restart job-scraper-web`, then check
   `curl -s localhost:5000/healthz`.
4. Make sure no deploy is queued (`cat data/logs/deploy.state`), then:
5. `touch /home/edu/job-scraper/.releases-enabled`.

To go back, delete `.releases-enabled` and restore the old crontab lines and unit file (BASE is
still updated on every deploy, so the old paths work).

**Rollback by hand** (the commit it rolls back is not redeployed until `main` moves):

```bash
cd /home/edu/job-scraper && ./deploy.sh --rollback   # previous release + restart + health check
```

`--bootstrap` and `--rollback` are only for use on the server: the forced command never passes
arguments. If you repoint by hand (`ln -sfn releases/<id> current` and `sudo systemctl restart
job-scraper-web`), the next call of `deploy.sh` will redeploy `origin/main`, so push a revert or
run `--rollback` instead.

### Health check and rollback

After the restart the worker checks, up to `DEPLOY_HEALTH_RETRIES` times (2 s apart, so the app
can start): `GET /healthz` must answer 200 (it opens the database read-only and reads
`job_posts`; it doesn't run migrations or take a write lock), and then `GET /` must answer 200
(the page renders; it takes a few seconds, hence the generous per-request timeouts).

If anything fails after `git pull` (dependencies, backup, restart or health check), the worker
puts the previous release back automatically (in releases mode it just repoints `current`; the
steps below are the in-place mode):

1. `git reset --hard <previous commit>`;
2. reinstalls the previous `requirements.txt` if it differed;
3. if the web app had been restarted, restarts it and runs the same health check.

The state becomes `failed` with a message saying what happened (`rolled back to <hash>,
healthy`, `... (the web app was not restarted)`, or `... but it is NOT healthy: check the web
app`), CI fails with it, and that commit is not retried until `main` moves. The database is not
rolled back (migrations must stay backward compatible); if it ever needs to be, restore the
pre-deploy backup (next section).

### Database migrations

Schema changes are versioned (`utils/db_migrations.py`, table `schema_migrations`) and applied
once, by the deploy: after the backup and before anything is switched or restarted it runs
`python -m scripts.migrate --allow-heavy --assume-idle` (it holds the scraper lock, so the scraper
is idle). A migration that fails is rolled back and stops the deploy with the live release
untouched. `SQLiteStorage()` no longer migrates on every init; it only checks the version, and
refuses a database that is behind the code.

Because old and new code overlap during a deploy, and a rollback puts the old code back on the new
schema, **migrations must be backward compatible**: add tables, nullable or defaulted columns and
indexes; never drop or rename something the previous release uses (do that over two releases).
Migrations that rewrite or scan a big table are flagged `heavy=True` and only run with
`--allow-heavy` while the scraper is idle. The full rules are at the top of
`utils/db_migrations.py`.

```bash
venv/bin/python -m scripts.migrate --status    # applied version and what is pending
venv/bin/python -m scripts.migrate             # apply (what the deploy runs)
```

The views and the aggregator / company lists are rebuilt from the code and `config/*.json` at
every run of the script. Exit codes: 0 ok, 1 failed, 2 a heavy migration is pending (or the
scraper, a backfill or a deploy is active) and nothing was applied. `/healthz` returns the
`schema_version`. The deploy that first ships this needs nothing special: a database without the
`schema_migrations` table is migrated to version 1 by the first process that opens it.

### Database backups

The database runs in WAL mode (switched on by `migrate()` at the deploy), so `jobs_master.db-wal`
and `-shm` sit next to it while it is open; they are part of the database.

Each deploy first runs `python -m scripts.backup_db` (the worker holds `scraper.lock`, so no
scraper is writing). It uses SQLite's online backup API, so the copy is consistent even while the
web app has the database open, and it includes data still in the `-wal` file. **Never copy
`jobs_master.db` with `cp` / `rsync` while the app runs.** A backup is a single standalone file,
`BACKUP_DIR/jobs_master-<UTC timestamp>.db` (default `data/backups/`, mode 600), verified with
`PRAGMA quick_check`. Only the newest `BACKUP_KEEP` (default 5) are kept, and old ones are deleted
only after a new backup succeeded.

- **Low disk space**: the backup is skipped (with a `BACKUP_SKIPPED` line in `deploy.log`) when
  free space in `BACKUP_DIR` is below 1.2 × (database + WAL) + 50 MiB, and the deploy goes on.
- **Backup error**: the deploy stops before restarting the service and is reported as failed.
- Manual backup: `venv/bin/python -m scripts.backup_db [--keep N] [--dir DIR]`.

Restore (only with the web app stopped and no scraper or backfill running; the DB path is
`DB_PATH`, default `data/database/jobs_master.db`):

```bash
sudo systemctl stop job-scraper-web
cat data/logs/scraper.lock 2>/dev/null     # must not name a live process
ls -1 data/backups/                        # pick a backup
cp data/backups/jobs_master-<timestamp>.db data/database/jobs_master.db
rm -f data/database/jobs_master.db-wal data/database/jobs_master.db-shm   # stale WAL of the old file
sudo systemctl start job-scraper-web
```

Backups live on the same disk as the database: they protect against a bad deploy or migration,
not against losing the disk. Copy them elsewhere if you need that.

### Required secrets

Stored in the `production` environment (Settings → Environments → production):

| Secret | Description |
|---|---|
| `TS_OAUTH_CLIENT_ID` | Tailscale OAuth client ID |
| `TS_OAUTH_SECRET` | Tailscale OAuth client secret |
| `DEPLOY_SSH_KEY` | Private key of the dedicated deploy key pair |
| `DEPLOY_HOST` | Server's Tailscale hostname or IP |
| `DEPLOY_USER` | SSH user on the server |

### One-time server setup

1. **sudoers**: let the deploy user restart the web app without a password, and nothing else
   (`sudo visudo -f /etc/sudoers.d/job-scraper-deploy`):
   ```
   edu ALL=(root) NOPASSWD: /usr/bin/systemctl restart job-scraper-web
   ```
2. **Deploy key**: generate a key pair used only for deploys (`ssh-keygen -t ed25519 -f deploy_key -N ""`),
   store the private key as `DEPLOY_SSH_KEY`, and add the public key to `~/.ssh/authorized_keys`
   on the server as a single line:
   ```
   command="/home/edu/job-scraper/deploy.sh",restrict ssh-ed25519 AAAA... github-actions-deploy
   ```
   `restrict` disables port forwarding, agent forwarding, X11 and PTY allocation.
3. **Tailscale**:
   - Define `tag:ci` in the tailnet policy file (`tagOwners`).
   - Create an OAuth client (trust credential) with only the **`auth_keys` write** scope,
     limited to `tag:ci`. Store its ID and secret as `TS_OAUTH_CLIENT_ID` / `TS_OAUTH_SECRET`.

### Recommended hardening

Not configured yet:

- **Tailscale ACL**: allow `tag:ci` to reach only the server on port 22, e.g.
  ```json
  "grants": [{ "src": ["tag:ci"], "dst": ["<server>"], "ip": ["tcp:22"] }]
  ```
- **Deployment branch rule** and the rules for `main`: see "Branch protection" above.
- **Source restriction on the deploy key**: prefix the `authorized_keys` line with
  `from="100.64.0.0/10",` so the key only works from Tailscale addresses.
- **Host key pinning**: every runner is new, so `StrictHostKeyChecking=accept-new` trusts
  whatever host key the server presents on first contact. Tailscale already authenticates the
  connection to the node, but for strict checking store the server's `ssh-keyscan` output as a
  `DEPLOY_KNOWN_HOSTS` secret, write it to the known_hosts file, and switch to
  `StrictHostKeyChecking=yes`.

### Branch protection

Every push to `main` deploys to production, so what can reach `main` is what can reach the
server. Today (checked 2026-12-06) `main` has **no protection**: anyone with write access can push
straight to it, force-push it or delete it, and the `production` environment accepts any branch.
Recommended:

**`main` (Settings → Rules → Rulesets → New branch ruleset, target the default branch):**

| Rule | Setting | Why |
|---|---|---|
| Restrict deletions | on | `main` is what production runs |
| Block force pushes | on | history is how `deploy.sh` fast-forwards and how rollbacks are traced |
| Require a pull request before merging | on, **0 required approvals** (solo repo; use 1 with a team) | nothing deploys without going through CI on a PR |
| Require status checks to pass | `test`, not "up to date with base" | a red or flaky `test` can't deploy; the `deploy` job is skipped on PRs, so it is not a required check |
| Bypass list | empty (don't exempt admins) | if CI is broken, fix it through a PR; to hotfix in an emergency, disable the ruleset for a moment, not the habit |

**`production` environment (Settings → Environments → production → Deployment branches and
tags → Selected branches → `main`)**: only workflow runs on `main` can read the deploy secrets
(this is the hardening listed below, and the one that matters if someone gets write access).
Don't add "required reviewers": it would stop deploys from being hands-off.

Also useful: Settings → General → "Automatically delete head branches" (the merged PR branches
pile up otherwise).

The same ruleset through the API (replace nothing; it applies to the default branch). Check the
result in Settings → Rules afterwards:

```bash
gh api -X POST repos/eduardorichards/webscraper/rulesets --input - <<'JSON'
{
  "name": "Protect main",
  "target": "branch",
  "enforcement": "active",
  "conditions": { "ref_name": { "include": ["~DEFAULT_BRANCH"], "exclude": [] } },
  "bypass_actors": [],
  "rules": [
    { "type": "deletion" },
    { "type": "non_fast_forward" },
    { "type": "pull_request", "parameters": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": false,
        "require_code_owner_review": false,
        "require_last_push_approval": false,
        "required_review_thread_resolution": false } },
    { "type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": false,
        "required_status_checks": [ { "context": "test" } ] } }
  ]
}
JSON
```

With this on, work happens on a branch and a pull request (as in this repo's history), merged with
the GitHub button; a plain `git push origin main` is rejected.

### If something goes wrong

All commands run on the server in `/home/edu/job-scraper`.

| Situation | What to do |
|---|---|
| What is live? | `readlink current` (the release), `cat current/.commit`, `curl -s localhost:5000/healthz` (also shows `schema_version`), `cat data/logs/deploy.state` |
| CI step says "still queued on the server" | Normal: a scraper run or backfill holds the lock. `tail -f data/logs/deploy.log`; cron runs log `Deploy pending ... skipping run` meanwhile. It deploys by itself when the run ends and Telegram says so |
| CI or Tailscale can't reach the server | `./deploy.sh` on the server does the same thing (queues the deploy and returns); follow it with `cat data/logs/deploy.state` |
| Deploy failed | The CI step and Telegram show why (`rolled back to <hash>, healthy` = nothing to do but fix the cause). Details in `data/logs/deploy.log`. Push the fix; that commit is deployed normally. `rm data/logs/deploy.state` retries the same commit |
| 🚨 failed **and** not healthy | `sudo systemctl status job-scraper-web`, `sudo journalctl -u job-scraper-web -n 50 --no-pager`, then `./deploy.sh --rollback` (previous release) |
| Bad release that passed the health check | `./deploy.sh --rollback`; it is not redeployed until `main` moves, so push a revert |
| Bad data after a deploy or migration | Restore the pre-deploy backup ("Database backups"), with the web app stopped and no scraper running |
| Worker killed or server rebooted mid-deploy | `deploy.pending` goes stale (its PID is gone): cron removes it and resumes, and the next `./deploy.sh` queues the deploy again |
| No Telegram message | `./deploy.sh --notify-test`; check `.deploy-notify` ("Deploy notifications") |
| Go back to the old in-place deploy | `rm .releases-enabled`, restore the old crontab lines and unit file ("Release directories") |
| Stop deploys for a while | Settings → Actions → disable the workflow (or merge nothing); the server keeps running the live release |

## Metrics

The web app serves Prometheus metrics at `/metrics` (`utils/metrics.py`). Only this machine and
the tailnet may read it; anything else, or any request relayed by a proxy or tunnel, gets 404.
The scraper runs from cron, so its metrics are totals read (read-only, cached) from the database:
runs by source and status, jobs found and new, page-limit hits, per-template counters, time of the
last ok run, jobs in the analysis queue and the age of the oldest, database and WAL size, whether
the scraper / analysis locks are held and a deploy is pending, plus the web app's request count and
latency per route. Look at it with `curl http://localhost:5000/metrics` on the server.

The requests sent to LinkedIn are counted per hour in the `request_stats` table (migration 4):
requests, HTTP 429 answers, time spent waiting before retries, and how each page fetch ended (`ok`,
`closed`, `gave_up` after the 429 retries, `error`), for searches and job pages separately. They are
exposed as `jobscraper_linkedin_*` and shown in the Grafana dashboard. Use them to tune the pace
(`SCRAPE_*_DELAY`, `RETRY_DELAY`): change one value, wait a few hours with a full analysis queue, and
compare the `ok` fetches per hour and the 429 share.

### Storing the metrics (VictoriaMetrics + node_exporter)

`observability/` installs, on the always-on server, the part of the stack that must not have gaps:
VictoriaMetrics (time series database, 90 days of retention, scrapes every 30 s) and node_exporter
(CPU, memory, disk, network of the machine). Both are systemd services running the official
binaries, pinned and checked against their SHA-256 (no Docker). VictoriaMetrics listens on the
Tailscale IP, port 8428, so Grafana on another machine of the tailnet can query it; node_exporter
listens on 127.0.0.1 only. It scrapes `127.0.0.1:5000/metrics`, node_exporter and itself
(`observability/scrape.yml`).

```bash
cd /home/edu/job-scraper/current        # needs sudo (the password is asked)
sudo ./observability/install.sh         # install or upgrade; safe to run again
sudo ./observability/install.sh --status
curl -s "http://$(tailscale ip -4):8428/api/v1/query?query=jobscraper_jobs"
```
Change a version or checksum in the variables at the top of `install.sh` to upgrade. The data is in
`/var/lib/victoria-metrics`; the totals can always be rebuilt from SQLite, the gauges (queue size,
disk) cannot, which is why the storage lives on the server and not on a laptop.

### Grafana on the Mac

`observability/grafana/` runs Grafana in Docker on the Mac. It only reads: the data stays in the
server's VictoriaMetrics, so with the Mac off nothing is lost. The datasource, the dashboard
(`dashboards/job-scraper.json`: time since the last ok search, new jobs per hour, runs by status,
analysis queue, page-limit hits, locks, database size, request latency, server CPU / memory / disk)
and the provider are provisioned from files; edit the JSON in the repo, not in the UI.

```bash
cd observability/grafana
cp .env.example .env     # VM_URL=http://<server tailscale ip>:8428 and a password
docker compose up -d     # http://localhost:3000 (user admin)
docker compose down      # stop; the settings stay in the grafana-data volume
```
Needs the server part running (`install.sh`) and the Mac connected to Tailscale.

## Known Limitations

- At most 60 + 10 × (`SEARCH_MAX_PAGES` − 1) jobs per search and run (90 by default)
- Only extracts data visible on search results page (not full job descriptions)
- No explicit rate limiting (use responsibly)

## Dependencies

- requests
- beautifulsoup4
- lxml
- pandas
- python-dotenv
- prometheus-client (`/metrics`)
- selenium (for future features)

## License

MIT
