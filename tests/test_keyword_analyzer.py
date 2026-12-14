"""KeywordAnalyzer: word-boundary counting, case handling and the summary."""
import unittest

from scraper.analyzers.keyword_analyzer import KeywordAnalyzer
from scraper.models.keyword_config import KeywordConfig, MAX_SCORED_MATCHES


def make_analyzer(keywords, weights=None, case_sensitive=False):
    config = KeywordConfig(keywords=keywords, weights=weights,
                           case_sensitive=case_sensitive)
    return KeywordAnalyzer(config)


class AnalyzeTests(unittest.TestCase):
    def test_counts_every_occurrence(self):
        analyzer = make_analyzer(["Python"])
        result = analyzer.analyze("Python, python and PYTHON.")
        self.assertEqual(result, {"Python": 3})

    def test_word_boundaries(self):
        analyzer = make_analyzer(["Java", "Go"])
        result = analyzer.analyze("We use JavaScript, Django and Java. Good luck, go!")
        self.assertEqual(result["Java"], 1)  # not JavaScript
        self.assertEqual(result["Go"], 1)    # not Good / Django ("go!" counts)

    def test_case_insensitive_by_default(self):
        analyzer = make_analyzer(["AWS"])
        self.assertEqual(analyzer.analyze("aws and Aws")["AWS"], 2)

    def test_case_sensitive(self):
        analyzer = make_analyzer(["AWS"], case_sensitive=True)
        self.assertEqual(analyzer.analyze("aws, Aws and AWS")["AWS"], 1)

    def test_phrase(self):
        analyzer = make_analyzer(["REST API"])
        self.assertEqual(analyzer.analyze("Build a REST API; rest api design")["REST API"], 2)

    def test_regex_characters_are_escaped(self):
        analyzer = make_analyzer(["Node.js"])
        result = analyzer.analyze("Node.js yes, NodeXjs no")
        self.assertEqual(result["Node.js"], 1)

    def test_keyword_starting_or_ending_with_symbol_never_matches(self):
        # Known limitation: \b needs a word character next to the boundary, so
        # "C++", ".NET" and "C#" are never found. No configured keyword is
        # affected; fixing it changes scores (bump SCORER_VERSION).
        analyzer = make_analyzer(["C++", ".NET", "C#"])
        result = analyzer.analyze("We use C++, .NET and C# daily")
        self.assertEqual(result, {"C++": 0, ".NET": 0, "C#": 0})

    def test_empty_or_missing_description(self):
        analyzer = make_analyzer(["Python", "AWS"])
        zeros = {"Python": 0, "AWS": 0}
        self.assertEqual(analyzer.analyze(""), zeros)
        self.assertEqual(analyzer.analyze(None), zeros)

    def test_analyze_batch(self):
        analyzer = make_analyzer(["Python"])
        result = analyzer.analyze_batch({"1": "Python", "2": "Java", "3": ""})
        self.assertEqual(result, {"1": {"Python": 1}, "2": {"Python": 0},
                                  "3": {"Python": 0}})


class SummaryTests(unittest.TestCase):
    def test_summary_values(self):
        analyzer = make_analyzer(["Python", "AWS", "Java", "Go"],
                                 weights={"Python": 2.0, "AWS": 6.0})
        summary = analyzer.get_summary({"Python": 1, "AWS": 5, "Java": 0, "Go": 0})
        self.assertEqual(summary["total_matches"], 6)
        self.assertEqual(summary["matched_keywords"], ["Python", "AWS"])
        self.assertEqual(summary["match_percentage"], 50.0)
        # Python 1 x 2.0 + AWS capped at MAX_SCORED_MATCHES x 6.0
        self.assertEqual(summary["weighted_score"], 2.0 + MAX_SCORED_MATCHES * 6.0)

    def test_unlisted_weight_defaults_to_one(self):
        analyzer = make_analyzer(["Python"])
        self.assertEqual(analyzer.get_summary({"Python": 1})["weighted_score"], 1.0)

    def test_no_keywords_gives_zero_percentage(self):
        analyzer = make_analyzer([])
        summary = analyzer.get_summary({})
        self.assertEqual(summary["match_percentage"], 0)
        self.assertEqual(summary["matched_keywords"], [])
        self.assertEqual(summary["weighted_score"], 0)


if __name__ == "__main__":
    unittest.main()
