"""scripts/check_health.py: outage alert (temp database, Telegram mocked, no network)."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from scripts import check_health
from utils.sqlite_storage import SQLiteStorage

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


def stamp(hours_ago):
    return (NOW - timedelta(hours=hours_ago)).strftime(check_health.TIMESTAMP_FORMAT)


class CheckHealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_dir = Path(self.tmp.name) / "logs"
        self.log_dir.mkdir()
        self.db = os.path.join(self.tmp.name, "jobs.db")
        with redirect_stdout(StringIO()):
            SQLiteStorage(db_file=self.db)
        self.notify = Path(self.tmp.name) / ".deploy-notify"
        self.notify.write_text("TELEGRAM_BOT_TOKEN=secret-token\nTELEGRAM_CHAT_ID=42\n")
        patcher = mock.patch.dict(os.environ, {"NOTIFY_FILE": str(self.notify)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sent = []

    def add_run(self, hours_ago, status="ok", name="Java AR"):
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO search_runs (template_name, started_at, finished_at, status)"
            " VALUES (?, ?, ?, ?)", (name, stamp(hours_ago + 0.1), stamp(hours_ago), status))
        conn.commit()
        conn.close()

    def send(self, token, chat_id, text):
        self.sent.append((token, chat_id, text))
        return True

    def run_check(self, **kwargs):
        with self.assertLogs(check_health.logger, level="INFO"):
            return check_health.check(self.db, self.log_dir, now=NOW, send=self.send, **kwargs)

    def state_file(self):
        return self.log_dir / check_health.STATE_NAME


class TestDecide(unittest.TestCase):
    def test_actions(self):
        old, recent = NOW - timedelta(hours=5), NOW - timedelta(hours=1)
        open_state = (NOW - timedelta(hours=2), NOW - timedelta(hours=2))
        old_state = (NOW - timedelta(hours=30), NOW - timedelta(hours=25))
        decide = check_health.decide
        self.assertEqual(decide(recent, NOW, None, 3, 24), "quiet")
        self.assertEqual(decide(old, NOW, None, 3, 24), "alert")
        self.assertEqual(decide(old, NOW, open_state, 3, 24), "quiet")
        self.assertEqual(decide(old, NOW, old_state, 3, 24), "remind")
        self.assertEqual(decide(recent, NOW, open_state, 3, 24), "recovered")
        self.assertEqual(decide(None, NOW, None, 3, 24), "quiet")


class TestCheck(CheckHealthTest):
    def test_recent_search_is_quiet(self):
        self.add_run(1)
        self.assertEqual(self.run_check(), "quiet")
        self.assertEqual(self.sent, [])
        self.assertFalse(self.state_file().exists())

    def test_stale_search_alerts_once(self):
        self.add_run(5)
        self.assertEqual(self.run_check(), "alert")
        self.assertEqual(len(self.sent), 1)
        token, chat_id, text = self.sent[0]
        self.assertEqual((token, chat_id), ("secret-token", "42"))
        self.assertIn("5.0 h", text)
        self.assertTrue(self.state_file().exists())
        self.assertEqual(self.run_check(), "quiet")  # Same outage: no second message
        self.assertEqual(len(self.sent), 1)

    def test_reminder_after_the_interval(self):
        self.add_run(40)
        check_health.write_state(self.state_file(), NOW - timedelta(hours=30),
                                 NOW - timedelta(hours=25))
        self.assertEqual(self.run_check(), "remind")
        self.assertIn("Still down", self.sent[0][2])
        alerted, reminded = check_health.read_state(self.state_file())
        self.assertEqual(alerted, NOW - timedelta(hours=30))  # Outage start kept
        self.assertEqual(reminded, NOW)

    def test_recovery_message_clears_the_state(self):
        self.add_run(5)
        self.run_check()
        self.add_run(0.5)
        self.assertEqual(self.run_check(), "recovered")
        self.assertIn("finishing again", self.sent[-1][2])
        self.assertFalse(self.state_file().exists())

    def test_errors_and_ats_runs_do_not_count_as_ok(self):
        self.add_run(5)
        self.add_run(0.5, status="error")
        self.add_run(0.5, name="ats:greenhouse:acme")
        self.assertEqual(self.run_check(), "alert")

    def test_no_history_is_quiet(self):
        self.assertEqual(self.run_check(), "quiet")
        self.assertEqual(self.sent, [])

    def test_missing_database_is_quiet(self):
        os.remove(self.db)
        with self.assertLogs(check_health.logger, level="INFO"):
            self.assertEqual(check_health.check(self.db, self.log_dir, now=NOW), "quiet")

    def test_pending_deploy_skips_the_check(self):
        self.add_run(5)
        (self.log_dir / "deploy.pending").write_text(f"{os.getpid()} 2026-12-15T11:00:00Z\n")
        self.assertEqual(self.run_check(), "skipped")
        self.assertEqual(self.sent, [])

    def test_dry_run_sends_nothing_and_keeps_no_state(self):
        self.add_run(5)
        self.assertEqual(self.run_check(dry_run=True), "alert")
        self.assertEqual(self.sent, [])
        self.assertFalse(self.state_file().exists())

    def test_thresholds_come_from_the_arguments(self):
        self.add_run(5)
        self.assertEqual(self.run_check(max_hours=6), "quiet")

    def test_failed_send_is_retried_next_time(self):
        self.add_run(5)
        with self.assertLogs(check_health.logger, level="INFO"):
            action = check_health.check(self.db, self.log_dir, now=NOW,
                                        send=lambda *a: False)
        self.assertEqual(action, "alert")
        self.assertFalse(self.state_file().exists())  # Next run alerts again
        self.assertEqual(self.run_check(), "alert")
        self.assertEqual(len(self.sent), 1)

    def test_without_telegram_it_only_logs(self):
        self.notify.unlink()
        self.add_run(5)
        with self.assertLogs(check_health.logger, level="WARNING") as logs:
            check_health.check(self.db, self.log_dir, now=NOW, send=self.send)
        self.assertEqual(self.sent, [])
        self.assertTrue(any("not configured" in line for line in logs.output))
        self.assertNotIn("secret-token", "".join(logs.output))


class TestTelegram(unittest.TestCase):
    def test_settings_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "n"
            path.write_text("TELEGRAM_BOT_TOKEN=abc\nTELEGRAM_CHAT_ID=7\n")
            self.assertEqual(check_health.read_telegram_settings(path), ("abc", "7"))
            path.write_text("TELEGRAM_BOT_TOKEN=abc\n")
            self.assertIsNone(check_health.read_telegram_settings(path))
            self.assertIsNone(check_health.read_telegram_settings(Path(tmp) / "missing"))

    def test_send_failure_never_leaks_the_token(self):
        error = OSError("failed: https://api.telegram.org/botsecret-token/sendMessage")
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertLogs(check_health.logger, level="WARNING") as logs:
                self.assertFalse(check_health.send_telegram("secret-token", "42", "hi"))
        self.assertNotIn("secret-token", "".join(logs.output))

    def test_send_posts_to_the_bot_url(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertTrue(check_health.send_telegram("tok", "42", "hello"))
        request = urlopen.call_args[0][0]
        self.assertEqual(request.full_url, "https://api.telegram.org/bottok/sendMessage")
        self.assertIn(b"chat_id=42", request.data)


if __name__ == "__main__":
    unittest.main()
