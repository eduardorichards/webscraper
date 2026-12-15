"""Title filter: always-skip words, the model's score, the queue order, the analysis."""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from scraper.core.keyword_matcher import KeywordMatcher
from scraper.models.keyword_config import KeywordConfig
from scripts import train_title_filter
from utils.sqlite_storage import SQLiteStorage
from utils.title_filter import TitleFilter, features, normalize

WEIGHTS = {"java": 5.0, "developer": 2.0, "sales": -6.0, "marketing": -6.0}
ALWAYS = ["lead", "manager", "gerente"]


def make_filter(min_score=-3.0):
    return TitleFilter(WEIGHTS, 0.0, min_score, ALWAYS)


class TestFeaturesAndScore(unittest.TestCase):
    def test_normalize_drops_accents_and_case(self):
        self.assertEqual(normalize("Líder Técnico"), "lider tecnico")

    def test_features_are_words_and_pairs(self):
        self.assertEqual(features("Java Backend Developer"),
                         {"java", "backend", "developer", "java backend", "backend developer"})

    def test_score_sums_known_words_and_ignores_unknown(self):
        self.assertEqual(make_filter().score("Java Developer"), 7.0)
        self.assertEqual(make_filter().score("Zzz Qqq"), 0.0)


class TestDecide(unittest.TestCase):
    def test_low_score_is_skipped_with_the_score_in_the_reason(self):
        skip, reason, score = make_filter().decide("Sales Specialist")
        self.assertTrue(skip)
        self.assertIn("score -6.0", reason)

    def test_good_title_is_kept(self):
        self.assertEqual(make_filter().decide("Java Developer")[:2], (False, None))

    def test_always_skip_words_win_even_with_tech_words(self):
        for title in ("Tech Lead Java", "Líder", "Java Engineering Manager", "Gerente de Java"):
            skip, reason, _ = make_filter().decide(title.replace("Líder", "Lead Developer"))
            self.assertTrue(skip, title)
            self.assertIn("management", reason)

    def test_whole_words_only(self):
        # "lead" must not match "leader of ..."-like longer words or "mislead"
        self.assertFalse(make_filter().decide("Java Developer for Misleading Ads")[0])

    def test_threshold_override(self):
        self.assertFalse(make_filter(min_score=-10).decide("Sales Specialist")[0])


class TestSplitQueue(unittest.TestCase):
    def test_skips_and_puts_likely_jobs_first_keeping_newest_first(self):
        jobs = [{"linkedin_job_id": "5", "title": "Zzz Specialist", "company": "A"},     # 0.0: likely
                {"linkedin_job_id": "4", "title": "Sales Specialist", "company": "A"},   # skipped
                {"linkedin_job_id": "3", "title": "Java Developer", "company": "B"},     # likely
                {"linkedin_job_id": "2", "title": "Marketing Intern", "company": "B"},   # skipped
                {"linkedin_job_id": "1", "title": "Lead Java", "company": "C"}]          # skipped
        # Make "Zzz" slightly negative so it is kept but not likely
        flt = TitleFilter(dict(WEIGHTS, zzz=-1.0), 0.0, -3.0, ALWAYS)
        kept, skipped = flt.split_queue(jobs)
        self.assertEqual([j["linkedin_job_id"] for j in kept], ["3", "5"])
        self.assertEqual([s[0] for s in skipped], ["4", "2", "1"])


class TestLoad(unittest.TestCase):
    def test_missing_model_turns_the_filter_off(self):
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(TitleFilter.load(model_file="/nonexistent/model.json"))

    def test_load_reads_model_and_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = os.path.join(tmp, "m.json")
            rules = os.path.join(tmp, "r.json")
            with open(model, "w") as f:
                json.dump({"prior": 1.0, "min_score": -2.0, "weights": {"java": 3.0}}, f)
            with open(rules, "w") as f:
                json.dump({"always_skip": ["boss"]}, f)
            flt = TitleFilter.load(model, rules)
            self.assertEqual(flt.score("java"), 4.0)
            self.assertTrue(flt.decide("The Boss")[0])
            self.assertEqual(TitleFilter.load(model, rules, min_score=9).min_score, 9)

    def test_shipped_model_loads_and_ranks_obvious_titles(self):
        flt = TitleFilter.load()
        self.assertIsNotNone(flt)
        self.assertFalse(flt.decide("Java Backend Developer")[0])
        for title in ("Sales Manager", "Marketing Specialist", "Administrative Assistant",
                      "Analista de Marketing", "Account Executive", "Product Owner",
                      "Social Media Specialist", "Analista de Compras", "Tech Lead Java",
                      "Scrum Master", "Recruiter"):
            self.assertTrue(flt.decide(title)[0], title)
        # Stack-specific and nearby roles stay in (the user wants to take part in those)
        for title in ("Salesforce Developer", "DevOps Engineer", "Data Engineer", "QA Engineer",
                      "Software Developer", "AI Engineer", "Desarrollador Java", "ServiceNow Developer",
                      "Estagiário de desenvolvimento", "Analista de Sistemas", "Data Analyst"):
            self.assertFalse(flt.decide(title)[0], title)


class TestAnalysisUsesTheFilter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "jobs.db")
        with redirect_stdout(StringIO()):
            self.storage = SQLiteStorage(db_file=self.db)
        conn = sqlite3.connect(self.db)
        conn.executemany(
            "INSERT INTO job_searches (linkedin_job_id, title, company, scraped_at)"
            " VALUES (?, ?, ?, ?)",
            [("4000000001", "Java Developer", "Acme", "2026-12-15T10:00:00Z"),
             ("4000000002", "Sales Specialist", "Acme", "2026-12-15T10:00:00Z"),
             ("4000000003", "Marketing Specialist", "Beta", "2026-12-15T10:00:00Z")])
        conn.commit()
        conn.close()

    def run_analysis(self, title_filter):
        matcher = KeywordMatcher(self.storage, KeywordConfig(keywords=["Java"]),
                                 title_filter=title_filter)
        fetched = []
        matcher.detail_scraper = mock.Mock()
        matcher.detail_scraper.scrape_job_details.side_effect = (
            lambda url: fetched.append(url) or None)
        with redirect_stdout(StringIO()), self.assertLogs(level="INFO"):
            matcher.analyze_jobs()
        return fetched

    def test_skipped_titles_are_never_fetched_and_are_recorded(self):
        fetched = self.run_analysis(make_filter())
        self.assertEqual(len(fetched), 1)
        self.assertIn("4000000001", fetched[0])
        conn = sqlite3.connect(self.db)
        rows = conn.execute("SELECT linkedin_job_id, reason FROM skipped_jobs ORDER BY 1").fetchall()
        conn.close()
        self.assertEqual([r[0] for r in rows], ["4000000002", "4000000003"])
        self.assertTrue(all(r[1].startswith("title filter") for r in rows))

    def test_without_a_filter_everything_is_fetched(self):
        self.assertEqual(len(self.run_analysis(None)), 3)


class TestTraining(unittest.TestCase):
    def test_model_learns_which_title_words_go_with_good_jobs(self):
        rows = []
        for i in range(600):
            rows.append((4000000000 + i, "Java Developer", 50))
            rows.append((4100000000 + i, "Sales Specialist", 2))
        prior, weights = train_title_filter.train(rows, 29)
        self.assertGreater(weights["java"], 1)
        self.assertLess(weights["sales"], -1)
        self.assertGreater(train_title_filter.score("Java Developer", prior, weights),
                           train_title_filter.score("Sales Specialist", prior, weights))


if __name__ == "__main__":
    unittest.main()
