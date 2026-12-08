from threading import Event, Thread
from time import monotonic

from fleet.github.checkout import git
from fleet.loop.run import INTERVAL
from fleet.store.accounts import AccountsStoreError
from fleet.tracking.supervise.code import checkout_head, record_loop_start

from .support import LoopCase


class CodeReloadTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.root = self.dir / "code"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fleet Tests")
        self.git("config", "user.email", "fleet@localhost")
        self.git("commit", "--allow-empty", "-m", "started")
        self.started = checkout_head(self.root)
        record_loop_start(self.accounts, self.root, self.started)
        self.loop.paused = True

    def git(self, *args):
        code, output = git(self.root, *args)
        self.assertEqual(code, 0, output)

    def advance(self):
        self.git("commit", "--allow-empty", "-m", "moved")

    def start_cycle(self):
        stop, ended = Event(), []
        self.addCleanup(stop.set)

        def run():
            self.loop.run(stop, 0.01)
            ended.append("stop" if stop.is_set() else "reload")

        thread = Thread(target=run, daemon=True)
        thread.start()
        return stop, ended, thread

    def wait_for_check(self):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            result = self.accounts.check_state("loop")["result"] or {}
            if result.get("checked_at") is not None:
                return result
            Event().wait(0.01)
        self.fail(self.logs)

    def test_a_running_job_keeps_the_cycle_alive_and_is_not_cancelled(self):
        self.advance()
        started, release, finished = Event(), Event(), []
        self.addCleanup(release.set)

        def work():
            started.set()
            release.wait()
            finished.append("ran")

        self.assertTrue(self.jobs.submit(("reload",), work))
        self.assertTrue(started.wait(5))
        _stop, ended, thread = self.start_cycle()
        self.wait_for_check()
        self.assertTrue(thread.is_alive(), self.logs)
        self.assertEqual(ended, [])
        self.assertEqual(self.jobs.state(("reload",)), "running")
        self.assertEqual(finished, [])
        release.set()
        thread.join(10)
        self.assertEqual(ended, ["reload"], self.logs)
        self.assertEqual(finished, ["ran"])
        self.assertEqual(self.jobs.state(("reload",)), "idle")

    def test_a_finished_check_on_a_stale_checkout_ends_the_cycle(self):
        self.advance()
        stop, ended, thread = self.start_cycle()
        thread.join(10)
        self.assertEqual(ended, ["reload"], self.logs)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(self.accounts.check_state("loop")["result"]["checked_at"])
        self.assertFalse(stop.is_set())

    def test_a_matching_head_does_not_end_the_cycle(self):
        stop, ended, thread = self.start_cycle()
        self.wait_for_check()
        Event().wait(0.3)
        self.assertEqual(ended, [], self.logs)
        self.assertTrue(thread.is_alive())
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_a_raising_accounts_check_read_is_logged_and_the_cycle_continues(self):
        def raising(kind):
            self.clock.now += INTERVAL
            raise AccountsStoreError("accounts check unreadable")

        self.accounts.check_state = raising
        started_at = self.clock.now
        stop, ended, thread = self.start_cycle()
        deadline = monotonic() + 5
        while monotonic() < deadline and sum("accounts check unreadable" in line for line in self.logs) < 2:
            Event().wait(0.01)
        self.assertGreaterEqual(sum("accounts check unreadable" in line for line in self.logs), 2, self.logs)
        self.assertGreaterEqual(self.clock.now - started_at, INTERVAL)
        self.assertTrue(thread.is_alive(), self.logs)
        self.assertEqual(ended, [])
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(ended, ["stop"], self.logs)

    def test_an_unreadable_head_does_not_end_the_cycle(self):
        plain = self.dir / "plain"
        plain.mkdir()
        record_loop_start(self.accounts, plain, "a" * 40)
        stop, ended, thread = self.start_cycle()
        self.wait_for_check()
        Event().wait(0.3)
        self.assertEqual(ended, [], self.logs)
        self.assertTrue(thread.is_alive())
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
