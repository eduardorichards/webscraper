"""Tests for deploy.sh: queueing, waiting for the scraper lock, deploy.pending,
status codes and the failed-deploy rule. Runs the script against a temp git
origin and clone with a fake systemctl, a fake pip and a local health server;
no network and no real service."""

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
}
DEPLOYED, FAILED, IN_PROGRESS = 0, 1, 10


class HealthServer:
    """Fake web app: /healthz answers 200 or 500, / answers 200 or 500 after a
    delay. `broken_file`: both fail while this file exists (a "bad commit")."""

    def __init__(self):
        outer = self
        self.healthy = True       # /healthz
        self.page_ok = True       # /
        self.healthz_delay = 0
        self.page_delay = 0
        self.broken_file = None
        self.paths = []
        self.posts = []           # (path, form fields) of POSTs: the Telegram API
        self.notify_status = 200

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.paths.append(self.path)
                broken = outer.broken_file is not None and os.path.exists(outer.broken_file)
                if self.path == "/healthz":
                    time.sleep(outer.healthz_delay)
                    ok = outer.healthy and not broken
                else:
                    time.sleep(outer.page_delay)
                    ok = outer.page_ok and not broken
                try:
                    self.send_response(200 if ok else 500)
                    self.end_headers()
                except OSError:  # curl gave up (--max-time)
                    pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                fields = parse_qs(self.rfile.read(length).decode("utf-8"))
                outer.posts.append((self.path, {k: v[0] for k, v in fields.items()}))
                self.send_response(outer.notify_status)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@unittest.skipUnless(shutil.which("bash") and shutil.which("git") and shutil.which("curl"),
                     "bash, git and curl are required")
class DeployCase(unittest.TestCase):
    """Temp origin + clone + fakes; the tests are in the subclasses."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        self.work = root / "work"
        self.app = root / "app"
        self.logs = root / "logs"
        self.calls = root / "systemctl_calls.txt"
        self.pip_calls = root / "pip_calls.txt"
        self.events = root / "events.txt"  # Order of backup / restart

        self._git(root, "init", "--bare", str(self.origin))
        self._git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")
        self.work.mkdir()
        self._git(self.work, "init")
        shutil.copy(str(PROJECT_ROOT / "deploy.sh"), str(self.work / "deploy.sh"))
        (self.work / "requirements.txt").write_text("requests\n")
        self._commit("initial")
        self._git(self.work, "push", str(self.origin), "HEAD:refs/heads/main")
        self._git(root, "clone", str(self.origin), str(self.app))

        self.health = HealthServer()
        self.addCleanup(self.health.close)
        self.health.broken_file = str(self.app / "BROKEN")
        (self.app / ".env").write_text("PORT=%d\nLOG_DIR=%s\n" % (self.health.port, self.logs))

        fake_systemctl = root / "systemctl"
        fake_systemctl.write_text(
            '#!/bin/sh\necho "$@" >> "%s"\necho systemctl >> "%s"\n' % (self.calls, self.events))
        fake_systemctl.chmod(0o755)
        self.backup_cwd = root / "backup_cwd.txt"
        self.fake_backup = self._script(
            root / "backup_ok", 'echo backup >> "%s"\npwd >> "%s"' % (self.events, self.backup_cwd))
        # "python -m venv DIR" creates DIR with a fake pip
        self.venv_calls = root / "venv_calls.txt"
        self.fake_python = self._script(root / "fakepython", (
            'if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then\n'
            '  mkdir -p "$3/bin"\n'
            '  printf \'#!/bin/sh\\necho "$@" >> "%s"\\n\' > "$3/bin/pip"\n'
            '  chmod +x "$3/bin/pip"\n'
            '  echo "$3" >> "%s"\n'
            'fi') % (self.pip_calls, self.venv_calls))
        self.migrate_cwd = root / "migrate_cwd.txt"
        self.fake_migrate = self._script(
            root / "migrate_ok", 'echo migrate >> "%s"\npwd >> "%s"' % (self.events, self.migrate_cwd))
        self.failing_migrate = self._script(root / "migrate_fail", 'echo "bad migration" >&2\nexit 1')
        self.failing_backup = self._script(root / "backup_fail", 'echo "disk exploded" >&2\nexit 1')
        pip = self.app / "venv" / "bin" / "pip"
        pip.parent.mkdir(parents=True)
        pip.write_text('#!/bin/sh\necho "$@" >> "%s"\n' % self.pip_calls)
        pip.chmod(0o755)

        self.env = dict(
            os.environ, DEPLOY_APP_DIR=str(self.app), DEPLOY_SYSTEMCTL=str(fake_systemctl),
            DEPLOY_BACKUP_CMD=str(self.fake_backup), DEPLOY_MIGRATE_CMD=str(self.fake_migrate),
            DEPLOY_PYTHON=str(self.fake_python),
            DEPLOY_NOTIFY_URL="http://127.0.0.1:%d" % self.health.port, DEPLOY_WAIT_POLL="0.2", DEPLOY_HEALTH_INTERVAL="0.1", DEPLOY_HEALTH_RETRIES="3", **GIT_ENV)
        self.addCleanup(self._kill_worker)
        self.sleepers = []
        self.addCleanup(self._kill_sleepers)

    # --- helpers ---

    @staticmethod
    def _script(path, body):
        path.write_text("#!/bin/sh\n%s\n" % body)
        path.chmod(0o755)
        return path

    def _git(self, cwd, *args):
        subprocess.run(["git"] + list(args), cwd=str(cwd), env=dict(os.environ, **GIT_ENV),
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _commit(self, message, **files):
        for name, content in files.items():
            (self.work / name).write_text(content)
        self._git(self.work, "add", "-A")
        self._git(self.work, "commit", "-m", message)

    def _push_commit(self, message="change", **files):
        self._commit(message, **files)
        self._git(self.work, "push", str(self.origin), "HEAD:refs/heads/main")

    def _head(self, repo):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), check=True,
                              stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()

    def _entry(self, **env):
        result = subprocess.run(["bash", str(self.app / "deploy.sh")],
                                env=dict(self.env, **env), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        return result.returncode, result.stdout + result.stderr

    def _wait_done(self, timeout=20, **env):
        deadline = time.time() + timeout
        while True:
            code, out = self._entry(**env)
            if code != IN_PROGRESS or time.time() > deadline:
                return code, out
            time.sleep(0.2)

    def _wait_for(self, condition, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if condition():
                return True
            time.sleep(0.1)
        return False

    def _hold_scraper_lock(self):
        """Simulate a running scraper: a live process whose PID is in the lock."""
        sleeper = subprocess.Popen(["sleep", "60"])
        self.sleepers.append(sleeper)
        self.logs.mkdir(exist_ok=True)
        (self.logs / "scraper.lock").write_text("%d\n" % sleeper.pid)
        return sleeper

    def _release_scraper_lock(self, sleeper):
        sleeper.terminate()
        sleeper.wait()
        (self.logs / "scraper.lock").unlink()

    def _hold_analysis_lock(self):
        """Simulate a running analysis (`main.py --phase analyze`, its own lock)."""
        sleeper = subprocess.Popen(["sleep", "60"])
        self.sleepers.append(sleeper)
        self.logs.mkdir(exist_ok=True)
        (self.logs / "analysis.lock").write_text("%d\n" % sleeper.pid)
        return sleeper

    def _kill_sleepers(self):
        for sleeper in self.sleepers:
            if sleeper.poll() is None:
                sleeper.kill()
                sleeper.wait()

    def _kill_worker(self):
        try:
            pid = int((self.logs / "deploy.worker.pid").read_text().strip())
            os.kill(pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass

    def _restarts(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def _log(self):
        path = self.logs / "deploy.log"
        return path.read_text() if path.exists() else ""


class TestDeploy(DeployCase):
    """In-place mode (no .releases-enabled): git pull in the checkout."""


    def test_up_to_date_does_nothing(self):
        code, out = self._entry()
        self.assertEqual(code, DEPLOYED, out)
        self.assertIn("Deployed ", out)
        self.assertEqual(self._restarts(), [])
        self.assertFalse((self.logs / "deploy.pending").exists())

    def test_new_commit_is_queued_then_deployed(self):
        self._push_commit(app_file="x\n")
        target = self._head(self.work)

        code, out = self._entry()
        self.assertEqual(code, IN_PROGRESS, out)
        self.assertIn("DEPLOY_STATE=pending", out)

        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self._head(self.app), target)
        self.assertEqual(self._restarts(), ["restart job-scraper-web"])
        self.assertEqual(self.pip_calls.exists(), False)  # requirements.txt unchanged
        # Nothing left behind: cron runs can start again
        for name in ("deploy.pending", "deploy.worker.pid", "scraper.lock"):
            self.assertFalse((self.logs / name).exists(), name)

    def test_backs_up_the_database_before_restarting(self):
        self._push_commit(app_file="x\n")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self.events.read_text().split(), ["backup", "migrate", "systemctl"])

    def test_failed_migration_stops_the_deploy_before_the_restart_and_undoes_the_pull(self):
        before = self._head(self.app)
        self._push_commit(app_file="x\n")
        env = {"DEPLOY_MIGRATE_CMD": str(self.failing_migrate)}
        self._entry(**env)
        code, out = self._wait_done(**env)
        self.assertEqual(code, FAILED, out)
        self.assertIn("Database migration failed", out)
        self.assertIn("rolled back to", out)
        self.assertEqual(self._head(self.app), before)
        self.assertEqual(self._restarts(), [])
        self.assertEqual(self.events.read_text().split(), ["backup"])  # The backup came first
        self.assertFalse((self.logs / "scraper.lock").exists())

    def test_failed_backup_stops_the_deploy_before_the_restart(self):
        self._push_commit(app_file="x\n")
        before = self._head(self.app)
        env = {"DEPLOY_BACKUP_CMD": str(self.failing_backup)}
        self._entry(**env)
        code, out = self._wait_done(**env)
        self.assertEqual(code, FAILED, out)
        self.assertIn("Database backup failed", out)
        self.assertIn("rolled back to", out)
        self.assertEqual(self._head(self.app), before)  # The pull was undone
        self.assertEqual(self._restarts(), [])
        self.assertFalse((self.logs / "deploy.pending").exists())
        self.assertFalse((self.logs / "scraper.lock").exists())

    def test_no_backup_when_there_is_nothing_to_deploy(self):
        code, _ = self._entry()
        self.assertEqual(code, DEPLOYED)
        self.assertFalse(self.events.exists())

    def test_reinstalls_dependencies_only_when_requirements_changed(self):
        self._push_commit(**{"requirements.txt": "requests\nflask\n"})
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertIn("-r requirements.txt", self.pip_calls.read_text())

    def test_waits_for_running_scraper_and_blocks_new_runs(self):
        sleeper = self._hold_scraper_lock()
        self._push_commit(app_file="x\n")
        before = self._head(self.app)

        code, _ = self._entry()
        self.assertEqual(code, IN_PROGRESS)
        self.assertTrue(self._wait_for(lambda: (self.logs / "deploy.pending").exists()))
        time.sleep(1)

        # Still waiting: nothing pulled, nothing restarted, run_scraper.sh would skip
        code, out = self._entry()
        self.assertEqual(code, IN_PROGRESS, out)
        self.assertIn("waiting for scraper run (PID %d)" % sleeper.pid, out)
        self.assertEqual(self._head(self.app), before)
        self.assertEqual(self._restarts(), [])
        pending_pid = int((self.logs / "deploy.pending").read_text().split()[0])
        self.assertTrue(_pid_alive(pending_pid))
        self.assertEqual((self.logs / "scraper.lock").read_text().strip(), str(sleeper.pid))
        # Calling again did not start a second worker
        self.assertEqual(self._log().count("Deploy worker started"), 1)

        self._release_scraper_lock(sleeper)
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertNotEqual(self._head(self.app), before)
        self.assertEqual(self._restarts(), ["restart job-scraper-web"])

    def test_waits_for_a_running_analysis_too(self):
        # The analysis has its own lock; the deploy needs both before touching anything
        sleeper = self._hold_analysis_lock()
        self._push_commit(app_file="x\n")
        before = self._head(self.app)

        code, _ = self._entry()
        self.assertEqual(code, IN_PROGRESS)
        self.assertTrue(self._wait_for(lambda: (self.logs / "deploy.pending").exists()))
        # It holds the scraper lock meanwhile, so no search starts under its feet
        self.assertTrue(self._wait_for(lambda: (self.logs / "scraper.lock").exists()))
        time.sleep(1)

        code, out = self._entry()
        self.assertEqual(code, IN_PROGRESS, out)
        self.assertIn("waiting for analysis run (PID %d)" % sleeper.pid, out)
        self.assertEqual(self._head(self.app), before)
        self.assertEqual(self._restarts(), [])
        self.assertEqual((self.logs / "analysis.lock").read_text().strip(), str(sleeper.pid))

        sleeper.terminate()
        sleeper.wait()
        (self.logs / "analysis.lock").unlink()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertNotEqual(self._head(self.app), before)
        # Both locks are gone once it is done
        self.assertFalse((self.logs / "scraper.lock").exists())
        self.assertFalse((self.logs / "analysis.lock").exists())

    def test_replaces_stale_analysis_lock(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.logs.mkdir(exist_ok=True)
        (self.logs / "analysis.lock").write_text("%d\n" % dead.pid)
        self._push_commit(app_file="x\n")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertIn("Stale lock file (PID %d), removing." % dead.pid, self._log())
        self.assertFalse((self.logs / "analysis.lock").exists())

    def test_replaces_stale_scraper_lock(self):
        self.logs.mkdir()
        dead = subprocess.Popen(["true"])
        dead.wait()
        (self.logs / "scraper.lock").write_text("%d\n" % dead.pid)
        self._push_commit(app_file="x\n")

        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertIn("Stale lock file", self._log())

    def test_timeout_notifies_once_and_keeps_waiting(self):
        sleeper = self._hold_scraper_lock()
        self._push_commit(app_file="x\n")
        before = self._head(self.app)

        self._entry(DEPLOY_WAIT_TIMEOUT="1")
        self.assertTrue(self._wait_for(lambda: "Still waiting after 1s" in self._log(), 8))
        time.sleep(1.5)

        log = self._log()
        self.assertEqual(log.count("Still waiting after 1s"), 1)
        self.assertIn("NOTIFY: ⏳ Deploy of", log)
        # Never forces: still pending, lock untouched, code untouched
        code, _ = self._entry()
        self.assertEqual(code, IN_PROGRESS)
        self.assertEqual(self._head(self.app), before)
        self.assertEqual(self._restarts(), [])
        self.assertTrue(_pid_alive(sleeper.pid))
        self.assertEqual((self.logs / "scraper.lock").read_text().strip(), str(sleeper.pid))

        # Once the scraper ends, it deploys
        self._release_scraper_lock(sleeper)
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)

    def test_failed_deploy_is_reported_and_not_retried_until_main_moves(self):
        before = self._head(self.app)
        self._push_commit(app_file="x\n")
        self.health.healthy = False  # Even the previous version fails: nothing to blame

        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, FAILED, out)
        self.assertIn("DEPLOY_STATE=failed", out)
        self.assertIn("NOT healthy", out)
        self.assertEqual(self._head(self.app), before)
        self.assertEqual(len(self._restarts()), 2)  # The deploy and the rollback

        code, out = self._entry()
        self.assertEqual(code, FAILED, out)
        self.assertEqual(len(self._restarts()), 2)  # No retry
        self.assertEqual(self._log().count("Deploy worker started"), 1)
        # A failed deploy must not leave cron blocked
        self.assertFalse((self.logs / "deploy.pending").exists())
        self.assertFalse((self.logs / "scraper.lock").exists())

        # A new commit is deployed normally
        self.health.healthy = True
        self._push_commit("fix", app_file="y\n")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self._head(self.app), self._head(self.work))

    def test_unhealthy_deploy_is_rolled_back_to_the_previous_commit(self):
        before = self._head(self.app)
        self._push_commit("bad commit", BROKEN="1\n")

        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, FAILED, out)
        self.assertIn("rolled back to %s, healthy" % before[:7], out)
        self.assertEqual(self._head(self.app), before)
        self.assertFalse((self.app / "BROKEN").exists())
        # Restarted for the deploy, then again on the old code
        self.assertEqual(len(self._restarts()), 2)
        self.assertEqual(self.health.paths[-2:], ["/healthz", "/"])  # And it checked it
        # The bad commit is not retried while main stays on it...
        code, _ = self._entry()
        self.assertEqual(code, FAILED)
        self.assertEqual(len(self._restarts()), 2)
        # ...but the fix on top of it is deployed
        (self.work / "BROKEN").unlink()
        self._push_commit("remove BROKEN")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self._head(self.app), self._head(self.work))

    def test_failing_page_rolls_back_even_if_healthz_is_fine(self):
        before = self._head(self.app)
        self._push_commit(app_file="x\n")
        self.health.page_ok = False
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, FAILED, out)
        self.assertEqual(self._head(self.app), before)
        self.assertIn("/healthz", self.health.paths)

    def test_slow_page_is_tolerated(self):
        self._push_commit(app_file="x\n")
        self.health.page_delay = 1.5  # Like GET / taking seconds
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(len(self._restarts()), 1)

    def test_health_requests_have_a_timeout(self):
        before = self._head(self.app)
        self._push_commit(app_file="x\n")
        self.health.healthz_delay = 3
        env = {"DEPLOY_HEALTH_TIMEOUT": "1", "DEPLOY_HEALTH_RETRIES": "2"}
        self._entry(**env)
        code, out = self._wait_done(**env)
        self.assertEqual(code, FAILED, out)
        self.assertEqual(self._head(self.app), before)

    def test_rollback_reinstalls_the_previous_dependencies(self):
        before = self._head(self.app)
        self._push_commit("bad deps", BROKEN="1\n", **{"requirements.txt": "requests\nflask\n"})
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, FAILED, out)
        self.assertEqual(self._head(self.app), before)
        self.assertEqual((self.app / "requirements.txt").read_text(), "requests\n")
        # Once for the new requirements, once to put the old ones back
        self.assertEqual(len(self.pip_calls.read_text().splitlines()), 2)

    def test_rollback_without_restart_when_the_backup_fails(self):
        before = self._head(self.app)
        self._push_commit("deps", **{"requirements.txt": "requests\nflask\n"})
        env = {"DEPLOY_BACKUP_CMD": str(self.failing_backup)}
        self._entry(**env)
        code, out = self._wait_done(**env)
        self.assertEqual(code, FAILED, out)
        self.assertIn("the web app was not restarted", out)
        self.assertEqual(self._head(self.app), before)
        self.assertEqual(self._restarts(), [])

    def test_failure_with_nothing_to_roll_back_to(self):
        # Re-queued deploy of a commit that is already checked out
        head = self._head(self.app)
        self.logs.mkdir()
        (self.logs / "deploy.state").write_text(
            "state=pending\ntarget=%s\nmessage=queued\nupdated=x\n" % head)
        self.health.healthy = False
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, FAILED, out)
        self.assertIn("nothing to roll back to", out)
        self.assertEqual(self._head(self.app), head)

    def test_interrupted_worker_is_requeued(self):
        self._push_commit(app_file="x\n")
        self.logs.mkdir()
        # A worker that died after queueing: state says pending, nobody is running
        (self.logs / "deploy.state").write_text(
            "state=pending\ntarget=%s\nmessage=queued\nupdated=x\n" % self._head(self.work))
        (self.logs / "deploy.pending").write_text("999999999 2026-12-06T10:00:00Z\n")

        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertFalse((self.logs / "deploy.pending").exists())



class TestNotifications(DeployCase):
    """Telegram messages for deploy events (the API is the local fake server)."""

    TOKEN = "123456:ABC-def_GHI"

    def _configure(self, text=None):
        (self.app / ".deploy-notify").write_text(
            text or "TELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=42\n" % self.TOKEN)

    def _messages(self):
        return [fields["text"] for _, fields in self.health.posts]

    def test_nothing_is_sent_without_settings(self):
        self._push_commit(app_file="x\n")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self.health.posts, [])
        self.assertIn("NOTIFY: ✅ Deployed", self._log())  # Still logged

    def test_success_message(self):
        self._configure()
        self._push_commit("Add the shiny feature", app_file="x\n")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(len(self.health.posts), 1)
        path, fields = self.health.posts[0]
        self.assertEqual(path, "/bot%s/sendMessage" % self.TOKEN)
        self.assertEqual(fields["chat_id"], "42")
        self.assertRegex(fields["text"], r"^\[.+\] ✅ Deployed [0-9a-f]{7}: Add the shiny feature$")
        self.assertNotIn(self.TOKEN, self._log())

    def test_failed_deploy_with_rollback_message(self):
        self._configure()
        before = self._head(self.app)
        self._push_commit("Break the app", BROKEN="1\n")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, FAILED, out)
        self.assertEqual(len(self.health.posts), 1)
        text = self._messages()[0]
        self.assertIn("❌ Deploy of", text)
        self.assertIn("failed; rolled back to %s, healthy" % before[:7], text)
        self.assertIn("Break the app", text)

    def test_unhealthy_after_rollback_is_flagged_as_an_alarm(self):
        self._configure()
        self._push_commit("Break everything", app_file="x\n")
        self.health.healthy = False  # The previous version fails too
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, FAILED, out)
        self.assertIn("🚨 Deploy of", self._messages()[0])
        self.assertIn("NOT healthy", self._messages()[0])

    def test_long_wait_is_notified_once(self):
        self._configure()
        sleeper = subprocess.Popen(["sleep", "60"])
        self.sleepers.append(sleeper)
        self.logs.mkdir(exist_ok=True)
        (self.logs / "scraper.lock").write_text("%d\n" % sleeper.pid)
        self._push_commit(app_file="x\n")

        self._entry(DEPLOY_WAIT_TIMEOUT="1")
        self.assertTrue(self._wait_for(lambda: self.health.posts, 8))
        time.sleep(1.5)
        self.assertEqual(len(self.health.posts), 1)
        self.assertIn("⏳ Deploy of", self._messages()[0])
        self.assertIn("still pending after 1s", self._messages()[0])
        self.assertEqual(self._restarts(), [])  # Notifying doesn't force anything

    def test_a_failing_telegram_never_fails_the_deploy(self):
        self._configure()
        self.health.notify_status = 401  # Wrong token
        self._push_commit(app_file="x\n")
        self._entry()
        code, out = self._wait_done()
        self.assertEqual(code, DEPLOYED, out)
        log = self._log()
        self.assertIn("The Telegram notification could not be sent", log)
        self.assertNotIn(self.TOKEN, log)  # Not even in curl's error text

    def test_unreachable_telegram_never_fails_the_deploy(self):
        self._configure()
        self._push_commit(app_file="x\n")
        env = {"DEPLOY_NOTIFY_URL": "http://127.0.0.1:1"}  # Nothing listens
        self._entry(**env)
        code, out = self._wait_done(**env)
        self.assertEqual(code, DEPLOYED, out)
        self.assertIn("could not be sent", self._log())
        self.assertNotIn(self.TOKEN, self._log())

    def test_settings_file_needs_both_values(self):
        self._configure("TELEGRAM_BOT_TOKEN=%s\n" % self.TOKEN)
        self._push_commit(app_file="x\n")
        self._entry()
        self.assertEqual(self._wait_done()[0], DEPLOYED)
        self.assertEqual(self.health.posts, [])

    def _notify_test(self):
        return subprocess.run(
            ["bash", str(self.app / "deploy.sh"), "--notify-test"], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=30)

    def test_notify_test_command(self):
        result = self._notify_test()
        self.assertEqual(result.returncode, 1)  # Not configured
        self.assertIn("Not configured", result.stdout)

        self._configure("TELEGRAM_BOT_TOKEN= %s \nTELEGRAM_CHAT_ID=42\n" % self.TOKEN)
        result = self._notify_test()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Test message sent", result.stdout)
        self.assertIn("Test message from deploy.sh", self._messages()[0])

        self.health.notify_status = 400
        result = self._notify_test()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not send", result.stdout)
        self.assertNotIn(self.TOKEN, result.stdout)  # curl's error text is scrubbed


class TestReleases(DeployCase):
    """Releases mode: releases/<id>, shared venvs, atomic `current`."""

    def setUp(self):
        super().setUp()
        (self.app / "data").mkdir()
        self.initial_id = self._head(self.app)[:12]
        code, out = self._deploy_sh("--bootstrap")
        self.assertEqual(code, 0, out)
        (self.app / ".releases-enabled").write_text("")
        # The "bad commit" marker lives in the live release, not in the checkout
        self.health.broken_file = str(self.app / "current" / "BROKEN")

    def _deploy_sh(self, *args, **env):
        result = subprocess.run(["bash", str(self.app / "deploy.sh")] + list(args),
                                env=dict(self.env, **env), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        return result.returncode, result.stdout + result.stderr

    def _deploy(self, **env):
        self._entry(**env)
        return self._wait_done(**env)

    def _release(self, commit_id):
        return self.app / "releases" / commit_id[:12]

    def _current(self):
        return Path(os.readlink(str(self.app / "current")))

    def _releases(self):
        return sorted(p.name for p in (self.app / "releases").iterdir() if p.is_dir())

    def _venvs(self):
        return sorted(p.name for p in (self.app / "venvs").iterdir())

    def test_bootstrap_builds_the_first_release_without_switching_mode(self):
        release = self._release(self.initial_id)
        self.assertEqual(self._current(), release)
        self.assertEqual((release / ".commit").read_text().strip(), self._head(self.app))
        self.assertTrue((release / "requirements.txt").exists())  # Exported from git
        self.assertFalse((release / ".git").exists())
        self.assertEqual(Path(os.readlink(str(release / "data"))), self.app / "data")
        self.assertEqual(Path(os.readlink(str(release / ".env"))), self.app / ".env")
        venv = Path(os.readlink(str(release / "venv")))
        self.assertEqual(venv.parent, self.app / "venvs")
        self.assertTrue((venv / ".ok").exists())
        self.assertEqual(len(self.pip_calls.read_text().splitlines()), 1)
        self.assertEqual(self._restarts(), [])

    def test_up_to_date_when_current_is_main(self):
        code, out = self._entry()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self._restarts(), [])

    def test_deploy_builds_a_release_and_switches_current(self):
        old = self._current()
        self._push_commit(app_file="x\n")
        target = self._head(self.work)

        code, out = self._deploy()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self._current(), self._release(target))
        self.assertEqual((self._release(target) / "app_file").read_text(), "x\n")
        self.assertTrue(old.exists())  # The previous release is kept
        self.assertEqual(self._restarts(), ["restart job-scraper-web"])
        # Same requirements.txt: the virtualenv is shared, not rebuilt
        self.assertEqual(os.readlink(str(self._release(target) / "venv")),
                         os.readlink(str(old / "venv")))
        self.assertEqual(len(self.venv_calls.read_text().splitlines()), 1)
        # The backup ran with the new release's code, before the switch/restart
        self.assertEqual(self.events.read_text().split(), ["backup", "migrate", "systemctl"])
        self.assertEqual(Path(self.backup_cwd.read_text().strip()).name, target[:12])
        self.assertEqual(Path(self.migrate_cwd.read_text().strip()).name, target[:12])
        # The checkout (and so deploy.sh) follows main
        self.assertEqual(self._head(self.app), target)

    def test_new_requirements_get_their_own_virtualenv(self):
        old = self._current()
        self._push_commit(**{"requirements.txt": "requests\nflask\n"})
        target = self._head(self.work)

        code, out = self._deploy()
        self.assertEqual(code, DEPLOYED, out)
        self.assertNotEqual(os.readlink(str(self._release(target) / "venv")),
                            os.readlink(str(old / "venv")))
        self.assertEqual(len(self._venvs()), 2)
        self.assertEqual(len(self.venv_calls.read_text().splitlines()), 2)

    def test_unhealthy_release_is_rolled_back_by_pointing_current_back(self):
        old = self._current()
        self._push_commit("bad commit", BROKEN="1\n")
        target = self._head(self.work)

        code, out = self._deploy()
        self.assertEqual(code, FAILED, out)
        self.assertIn("rolled back to %s, healthy" % old.name, out)
        self.assertEqual(self._current(), old)
        self.assertEqual(len(self._restarts()), 2)
        self.assertEqual(self.health.paths[-2:], ["/healthz", "/"])
        # Not retried while main stays on the bad commit
        code, _ = self._entry()
        self.assertEqual(code, FAILED)
        self.assertEqual(len(self._restarts()), 2)
        # The live version is still the old one, so a fix is a normal deploy
        (self.work / "BROKEN").unlink()
        self._push_commit("fix")
        code, out = self._deploy()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self._current(), self._release(self._head(self.work)))
        # The release that failed was never live: the next successful deploy removes it
        self.assertFalse(self._release(target).exists())

    def test_failed_backup_switches_nothing(self):
        old = self._current()
        self._push_commit(app_file="x\n")
        env = {"DEPLOY_BACKUP_CMD": str(self.failing_backup)}
        code, out = self._deploy(**env)
        self.assertEqual(code, FAILED, out)
        self.assertIn("nothing was switched", out)
        self.assertEqual(self._current(), old)
        self.assertEqual(self._restarts(), [])

    def test_failed_migration_switches_nothing(self):
        old = self._current()
        self._push_commit(app_file="x\n")
        env = {"DEPLOY_MIGRATE_CMD": str(self.failing_migrate)}
        code, out = self._deploy(**env)
        self.assertEqual(code, FAILED, out)
        self.assertIn("Database migration failed", out)
        self.assertIn("nothing was switched", out)
        self.assertEqual(self._current(), old)
        self.assertEqual(self._restarts(), [])

    def test_first_release_without_a_previous_one_has_nothing_to_roll_back_to(self):
        (self.app / "current").unlink()
        self._push_commit("bad", BROKEN="1\n")
        code, out = self._deploy()
        self.assertEqual(code, FAILED, out)
        self.assertIn("nothing to roll back to", out)

    def test_old_releases_and_unused_virtualenvs_are_pruned(self):
        env = {"DEPLOY_KEEP_RELEASES": "2"}
        self._push_commit(**{"requirements.txt": "requests\nflask\n"})
        ids = [self._head(self.work)[:12]]
        self.assertEqual(self._deploy(**env)[0], DEPLOYED)
        for n in range(2):
            self._push_commit("change %d" % n, app_file="%d\n" % n)
            ids.append(self._head(self.work)[:12])
            code, out = self._deploy(**env)
            self.assertEqual(code, DEPLOYED, out)

        # Newest two (and the live one, the newest): the initial release and the
        # first deploy are gone, and the virtualenv only they used with it
        self.assertEqual(self._releases(), sorted(ids[1:]))
        self.assertEqual(len(self._venvs()), 1)
        self.assertEqual(self._current(), self._release(ids[2]))

    def test_manual_rollback_points_current_at_the_previous_release(self):
        old = self._current()
        self._push_commit(app_file="x\n")
        target = self._head(self.work)
        self.assertEqual(self._deploy()[0], DEPLOYED)

        code, out = self._deploy_sh("--rollback")
        self.assertEqual(code, 0, out)
        self.assertEqual(self._current(), old)
        self.assertEqual(len(self._restarts()), 2)
        # deploy.sh doesn't redeploy the commit that was rolled back...
        code, out = self._entry()
        self.assertEqual(code, FAILED, out)
        self.assertIn("manual rollback", out)
        self.assertEqual(len(self._restarts()), 2)
        # ...until main moves
        self._push_commit("next", app_file="y\n")
        code, out = self._deploy()
        self.assertEqual(code, DEPLOYED, out)
        self.assertNotEqual(target, self._head(self.work))

    def test_manual_rollback_needs_a_previous_release(self):
        code, out = self._deploy_sh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertIn("no previous release", out)

    def test_manual_rollback_needs_releases_mode(self):
        (self.app / ".releases-enabled").unlink()
        code, out = self._deploy_sh("--rollback")
        self.assertEqual(code, 1, out)
        self.assertIn("Not in releases mode", out)

    def test_without_the_marker_the_old_in_place_deploy_is_used(self):
        (self.app / ".releases-enabled").unlink()
        old = self._current()
        self._push_commit(app_file="x\n")
        code, out = self._deploy()
        self.assertEqual(code, DEPLOYED, out)
        self.assertEqual(self._current(), old)  # No new release
        self.assertEqual(self._head(self.app), self._head(self.work))


if __name__ == "__main__":
    unittest.main()
