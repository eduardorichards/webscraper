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
class TestDeploy(unittest.TestCase):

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
        self.fake_backup = self._script(root / "backup_ok", 'echo backup >> "%s"' % self.events)
        self.failing_backup = self._script(root / "backup_fail", 'echo "disk exploded" >&2\nexit 1')
        pip = self.app / "venv" / "bin" / "pip"
        pip.parent.mkdir(parents=True)
        pip.write_text('#!/bin/sh\necho "$@" >> "%s"\n' % self.pip_calls)
        pip.chmod(0o755)

        self.env = dict(
            os.environ, DEPLOY_APP_DIR=str(self.app), DEPLOY_SYSTEMCTL=str(fake_systemctl),
            DEPLOY_BACKUP_CMD=str(self.fake_backup), DEPLOY_WAIT_POLL="0.2", DEPLOY_HEALTH_INTERVAL="0.1", DEPLOY_HEALTH_RETRIES="3", **GIT_ENV)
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

    # --- tests ---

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
        self.assertEqual(self.events.read_text().split(), ["backup", "systemctl"])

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
        self.assertIn("NOTIFY: Deploy of", log)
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


if __name__ == "__main__":
    unittest.main()
