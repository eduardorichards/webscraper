"""observability/: the install script and units stay consistent with the app."""
import re
import subprocess
import unittest
from pathlib import Path

OBS = Path(__file__).resolve().parent.parent / "observability"


def read(name):
    return (OBS / name).read_text()


class TestObservabilityFiles(unittest.TestCase):
    def test_install_script_is_valid_bash_and_executable(self):
        script = OBS / "install.sh"
        self.assertTrue(script.stat().st_mode & 0o111)
        subprocess.run(["bash", "-n", str(script)], check=True)

    def test_binaries_are_pinned_with_checksums(self):
        text = read("install.sh")
        for name in ("VM_SHA256", "NE_SHA256"):
            self.assertRegex(text, name + r'="[0-9a-f]{64}"')

    def test_scrapes_the_web_app_metrics_route(self):
        text = read("scrape.yml")
        self.assertIn("/metrics", text)
        self.assertIn("127.0.0.1:5000", text)
        self.assertIn("127.0.0.1:9100", text)
        self.assertIn("__LISTEN_ADDR__", text)  # filled in by install.sh

    def test_units_start_what_install_copies(self):
        install = read("install.sh")
        for unit in ("victoria-metrics.service", "node-exporter.service"):
            self.assertIn(unit, install)
            self.assertIn("ExecStart=/usr/local/bin/", read(unit))

    def test_nothing_listens_on_all_interfaces(self):
        for name in ("victoria-metrics.service", "node-exporter.service", "scrape.yml"):
            self.assertNotIn("0.0.0.0", read(name))
        self.assertIn("127.0.0.1:9100", read("node-exporter.service"))
        self.assertIsNone(re.search(r"httpListenAddr=:", read("victoria-metrics.service")))


if __name__ == "__main__":
    unittest.main()
