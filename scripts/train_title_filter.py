"""Train the title model of the analysis queue (utils/title_filter.py) from the analyzed jobs.

Reads the database read-only: every job with a description is a "hit" when its weighted_score
is at least --hit-score (5: it has real technical content; 29, the shortlist minimum, was too narrow:
it threw out stacks of interest that the keywords do not cover). Each word and word pair of the
title gets a weight, the log-odds ratio of being in a hit; the model is the prior plus the
weights of a title's words. Titles with an `always_skip` word are left out of the training.
The threshold is --min-score (default -1: below it a title looks clearly out of scope, e.g. sales or
marketing roles, while developer, QA, DevOps, data and niche-platform titles stay above it), or with
--skip-percent the score below which that share of all titles fall. A report on the
newest 20% (never seen in that part of the training) shows what skipping would have cost.

Usage:
    python -m scripts.train_title_filter [--db PATH] [--out FILE] [--skip-percent 30] [--dry-run]

Run it by hand now and then (new keywords, new interests, more data). Standard library only.
"""
import argparse
import json
import math
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.env import DB_PATH  # noqa: E402
from utils.title_filter import MODEL_FILE, RULES_FILE, always_skip_pattern, features, normalize  # noqa: E402

MIN_COUNT = 4       # Features seen in fewer titles are ignored
MIN_WEIGHT = 0.15   # Weights closer to 0 are not stored (keeps the file small)
SMOOTHING = 0.5

QUERY = """
    SELECT p.linkedin_job_id, s.title, p.weighted_score
    FROM job_posts p
    JOIN (SELECT linkedin_job_id, title, MIN(id) FROM job_searches GROUP BY linkedin_job_id) s
      ON s.linkedin_job_id = p.linkedin_job_id
    WHERE p.linkedin_job_id GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
      AND p.description IS NOT NULL AND p.description != ''
"""


def load_rows(db_file, always_skip):
    conn = sqlite3.connect(Path(db_file).resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        rows = conn.execute(QUERY).fetchall()
    finally:
        conn.close()
    pattern = always_skip_pattern(always_skip)
    rows = [(int(i), t, s) for i, t, s in rows
            if t and s is not None and not (pattern and pattern.search(normalize(t)))]
    rows.sort(key=lambda r: r[0])   # LinkedIn ids grow with time: oldest first
    return rows


def train(rows, hit_score):
    """(prior, weights) from (id, title, score) rows."""
    hits, misses = Counter(), Counter()
    n_hit = n_miss = 0
    for _, title, score in rows:
        hit = score >= hit_score
        n_hit += hit
        n_miss += not hit
        for feature in features(title):
            (hits if hit else misses)[feature] += 1
    prior = math.log((n_hit + 1) / (n_miss + 1))
    weights = {}
    for feature in set(hits) | set(misses):
        if hits[feature] + misses[feature] < MIN_COUNT:
            continue
        weight = (math.log((hits[feature] + SMOOTHING) / (n_hit + 2 * SMOOTHING))
                  - math.log((misses[feature] + SMOOTHING) / (n_miss + 2 * SMOOTHING)))
        if abs(weight) >= MIN_WEIGHT:
            weights[feature] = round(weight, 2)
    return prior, weights


def score(title, prior, weights):
    return prior + sum(weights.get(f, 0.0) for f in features(title))


def percentile(sorted_scores, percent):
    return sorted_scores[min(len(sorted_scores) - 1, int(len(sorted_scores) * percent / 100))]


def report(rows, hit_score, skip_percent, min_score=None):
    """Train on the oldest 80%, test on the newest 20%; returns the lines to print."""
    cut = int(len(rows) * 0.8)
    prior, weights = train(rows[:cut], hit_score)
    test = [(score(t, prior, weights), s) for _, t, s in rows[cut:]]
    all_scores = sorted(x for x, _ in test)
    threshold = percentile(all_scores, skip_percent) if min_score is None else min_score
    hits = sum(1 for _, s in test if s >= hit_score)
    kept_lost = sum(1 for x, s in test if x < threshold and s >= hit_score)
    skipped = sum(1 for x, _ in test if x < threshold)
    strong = sum(1 for _, s in test if s >= 29)
    strong_lost = sum(1 for x, s in test if x < threshold and s >= 29)
    return ["held-out check (train on the oldest 80%%, test on %d newer jobs):" % len(test),
            "  threshold %.2f skips %d%% of titles" % (threshold, 100 * skipped // max(1, len(test))),
            "  loses %d of %d jobs with score >= %g (%.1f%%)"
            % (kept_lost, hits, hit_score, 100 * kept_lost / max(1, hits)),
            "  loses %d of %d strong jobs, score >= 29 (%.1f%%)"
            % (strong_lost, strong, 100 * strong_lost / max(1, strong))]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--out", default=str(MODEL_FILE))
    parser.add_argument("--hit-score", type=float, default=5,
                        help="a job is a hit when its weighted_score is at least this (default 5)")
    parser.add_argument("--min-score", type=float, default=-1.0,
                        help="titles scoring below this are skipped (default -1)")
    parser.add_argument("--skip-percent", type=float, default=None,
                        help="instead of --min-score: the share of titles to skip")
    parser.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = parser.parse_args(argv)

    try:
        always_skip = json.loads(RULES_FILE.read_text(encoding="utf-8")).get("always_skip", [])
    except (OSError, ValueError):
        always_skip = []
    rows = load_rows(args.db, always_skip)
    if len(rows) < 1000:
        print("only %d analyzed jobs: not enough to train" % len(rows))
        return 1
    print("%d analyzed jobs; %.1f%% scored at least %g"
          % (len(rows), 100 * sum(1 for *_, s in rows if s >= args.hit_score) / len(rows),
             args.hit_score))
    explicit = None if args.skip_percent is not None else args.min_score
    print("\n".join(report(rows, args.hit_score, args.skip_percent, explicit)))

    prior, weights = train(rows, args.hit_score)
    scores = sorted(score(t, prior, weights) for _, t, _ in rows)
    min_score = (round(percentile(scores, args.skip_percent), 2) if args.skip_percent is not None
                 else args.min_score)
    share = 100 * sum(1 for x in scores if x < min_score) / len(scores)
    print("model: %d weights, threshold %.2f (skips %.0f%% of the titles it was trained on)"
          % (len(weights), min_score, share))
    if args.dry_run:
        return 0
    model = {"trained_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "jobs": len(rows), "hit_score": args.hit_score,
             "prior": round(prior, 4), "min_score": min_score, "weights": weights}
    Path(args.out).write_text(json.dumps(model, ensure_ascii=False, separators=(",", ":")) + "\n",
                              encoding="utf-8")
    print("wrote %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
