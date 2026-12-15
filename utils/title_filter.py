"""Title filter of the analysis queue: decide from the title alone whether a job is worth
fetching, so the detail requests (most of the time goes into waiting out HTTP 429s) go to the
jobs that can matter.

Applied before any request to LinkedIn, in this order:
1. `always_skip` words (config/title_filter.json): Lead, Manager, Gerente... skipped whatever
   else the title says.
2. `never_skip` words (same file): stacks and areas of interest that the model, trained on the
   main keywords, would not like (Salesforce, ServiceNow, security, data...): always analyzed.
3. A model trained on the jobs already analyzed (scripts/train_title_filter.py ->
  config/title_model.json): every word and word pair of a title has a weight (how often it went
  with a job that scored well, as a log-odds ratio); a title's score is the prior plus the
  weights of its words. Below `min_score` the job is skipped; the rest are analyzed
  likeliest-first.

Skipped jobs are recorded in `skipped_jobs` (SQLiteStorage.skip_jobs) with the reason, so they can
be listed and put back. Python 3.8, standard library only.
"""
import json
import logging
import re
import unicodedata
from pathlib import Path

logger = logging.getLogger(__name__)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
MODEL_FILE = CONFIG_DIR / "title_model.json"
RULES_FILE = CONFIG_DIR / "title_filter.json"
LIKELY_SCORE = 0.0   # At or above: analyzed first
_TOKEN = re.compile(r"[a-z0-9+#.]+")


def normalize(title):
    """Lower case, without accents."""
    return unicodedata.normalize("NFKD", (title or "").lower()).encode("ascii", "ignore").decode()


def features(title):
    """Words and word pairs of a title (the model's vocabulary)."""
    words = _TOKEN.findall(normalize(title))
    found = set(words)
    found.update(words[i] + " " + words[i + 1] for i in range(len(words) - 1))
    return found


def always_skip_pattern(words):
    cleaned = [re.escape(normalize(w)) for w in words if w and w.strip()]
    if not cleaned:
        return None
    return re.compile(r"\b(" + "|".join(cleaned) + r")\b")


class TitleFilter:
    def __init__(self, weights, prior, min_score, always_skip=(), never_skip=()):
        self.weights = weights
        self.prior = prior
        self.min_score = min_score
        self._always = always_skip_pattern(always_skip)
        self._never = always_skip_pattern(never_skip)

    @classmethod
    def load(cls, model_file=MODEL_FILE, rules_file=RULES_FILE, min_score=None):
        """The filter from the JSON files, or None when there is no model (the filter is off).
        `min_score` overrides the model's own threshold."""
        try:
            model = json.loads(Path(model_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.warning("Title filter off: no usable model (%s)", e)
            return None
        try:
            rules = json.loads(Path(rules_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rules = {}
        return cls(model["weights"], model["prior"],
                   model["min_score"] if min_score is None else min_score,
                   rules.get("always_skip", []), rules.get("never_skip", []))

    def score(self, title):
        total = self.prior
        for feature in features(title):
            total += self.weights.get(feature, 0.0)
        return total

    def decide(self, title):
        """(skip, reason, score): reason is None when the job is kept."""
        score = self.score(title)
        if self._always and self._always.search(normalize(title)):
            return True, "title filter: lead / management word", score
        if score < self.min_score and not (self._never and self._never.search(normalize(title))):
            return True, "title filter: score %.1f" % score, score
        return False, None, score

    def split_queue(self, jobs):
        """(kept, skipped) for the queue rows (dicts with linkedin_job_id and title).

        `kept` keeps the queue's order (newest first) but puts the likely ones (score at or
        above LIKELY_SCORE) ahead of the rest; `skipped` is a list of
        (job_id, title, company, reason)."""
        likely, unlikely, skipped = [], [], []
        for job in jobs:
            skip, reason, score = self.decide(job.get("title"))
            if skip:
                skipped.append((job["linkedin_job_id"], job.get("title"), job.get("company"), reason))
            elif score >= LIKELY_SCORE:
                likely.append(job)
            else:
                unlikely.append(job)
        return likely + unlikely, skipped
