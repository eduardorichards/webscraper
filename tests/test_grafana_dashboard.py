"""observability/grafana: the dashboard JSON is valid and only uses metrics the app exposes."""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GRAFANA = ROOT / "observability" / "grafana"
NODE_METRIC = re.compile(r"\bnode_[a-z_]+")
APP_METRIC = re.compile(r"\bjobscraper_[a-z_]+")


def dashboard():
    return json.loads((GRAFANA / "dashboards" / "job-scraper.json").read_text())


def expressions():
    return [t["expr"] for p in dashboard()["panels"] for t in p["targets"]]


class TestDashboard(unittest.TestCase):
    def test_every_panel_has_a_query_and_a_unique_id(self):
        panels = dashboard()["panels"]
        self.assertEqual(len({p["id"] for p in panels}), len(panels))
        for p in panels:
            self.assertTrue(p["targets"], p["title"])

    def test_app_metrics_exist_in_the_exporter(self):
        source = (ROOT / "utils" / "metrics.py").read_text()
        for expr in expressions():
            for name in APP_METRIC.findall(expr):
                # Counters are exposed with _total; histograms with _bucket
                base = re.sub(r"_(total|bucket|sum|count)$", "", name)
                self.assertIn('"%s"' % base, source, name)

    def test_datasource_uid_matches_the_provisioned_one(self):
        provisioned = (GRAFANA / "provisioning" / "datasources" / "victoria.yml").read_text()
        uid = re.search(r"uid:\s*(\S+)", provisioned).group(1)
        for p in dashboard()["panels"]:
            self.assertEqual(p["datasource"]["uid"], uid)

    def test_compose_binds_to_this_machine_only(self):
        compose = (GRAFANA / "docker-compose.yml").read_text()
        self.assertIn('"127.0.0.1:3000:3000"', compose)
        self.assertNotIn("0.0.0.0", compose)

    def test_node_metrics_are_the_standard_ones(self):
        for expr in expressions():
            for name in NODE_METRIC.findall(expr):
                self.assertTrue(name.startswith(("node_cpu_", "node_memory_", "node_filesystem_")), name)


if __name__ == "__main__":
    unittest.main()
