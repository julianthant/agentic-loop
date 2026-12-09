import io
from contextlib import redirect_stderr
from threading import Event, Thread
from time import monotonic

from fleet.github.checkout import git
from fleet.loop.mail.registration import register
from fleet.loop.run import INTERVAL
from fleet.loop.run.questions import mail_job
from fleet.store import DecisionsStore, open_project
from fleet.store.accounts import AccountsStoreError
from fleet.tracking.supervise import LOOP_DOWN_AFTER, Supervisor
from fleet.tracking.supervise.code import checkout_head, record_loop_start

from .support import Clock, LoopCase, LoopOrca, drain_relays

EXIT = "fleet loop: the checkout moved past the commit this loop started from; exiting"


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
        self.accounts.record_check("loop_run", {"checked_at": 1, "run": "run_fleet", "terminal": "term_loop"})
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
        self.assertNotIn(EXIT, self.logs)
        self.assertIsNone(self.accounts.check_state("loop_exit")["result"])
        release.set()
        thread.join(10)
        self.assertEqual(ended, ["reload"], self.logs)
        self.assertEqual([line for line in self.logs if line == EXIT], [EXIT])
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
        self.assertEqual([line for line in self.logs if line == EXIT], [EXIT])
        record = self.accounts.check_state("loop_exit")["result"]
        self.assertEqual((record["reason"], record["terminal"], record["exited_at"]),
                         ("code", "term_loop", self.clock.now))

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


class ListingOrca(LoopOrca):
    def call(self, *args, timeout=None):
        if args[:2] == ("terminal", "list"):
            self.record("call", args=args)
            return {"terminals": [{"handle": handle, "title": title} for handle, title in self.titles.items()]}
        return super().call(*args, timeout=timeout)

    def close_terminal(self, terminal):
        super().close_terminal(terminal)
        self.titles.pop(terminal, None)


class CodeChangeRestartTest(CodeReloadTest):
    orca_type = ListingOrca

    def test_a_seen_exit_restarts_one_tab_and_delivers_the_reply_after_it_starts(self):
        orca = self.orcas["mac"]
        orca.titles["term_loop"] = "fleet loop"
        self.advance()
        _stop, ended, thread = self.start_cycle()
        thread.join(10)
        drain_relays()
        self.assertEqual(ended, ["reload"])
        self.assertEqual([line for line in self.logs if line == EXIT], [EXIT])
        exit_record = self.accounts.check_state("loop_exit")["result"]
        checked_at = self.accounts.check_state("loop")["result"]["checked_at"]
        self.assertEqual((exit_record["reason"], exit_record["terminal"]), ("code", "term_loop"))
        self.assertLessEqual(checked_at, exit_record["exited_at"])

        self.open_lease(age=60)
        [lease] = self.leases()
        orca.inbox = [{"id": "msg_q", "type": "question", "body": "Which base?",
                       "from_handle": f"dispatch:{lease.session.dispatch}"}]
        with open_project(self.project.database) as store:
            store.open_question("msg_q", lease.session.dispatch)
        mail_job(orca, self.accounts.path, self.logs.append, [self.project])()
        drain_relays()
        orca.titles["term_operator"] = "Current turn"
        register(self.accounts, "term_operator")
        mail_job(orca, self.accounts.path, self.logs.append, [self.project])()
        drain_relays()
        [forwarded] = DecisionsStore(self.accounts.path).list_decisions()
        self.assertIsNotNone(forwarded.forward_id)
        orca.inbox = [{"id": "msg_answer", "type": "status", "thread_id": forwarded.forward_id, "body": "use main"}]

        clock = Clock(exit_record["exited_at"])
        command = "fleet loop /checkouts/app"
        supervisor = Supervisor(self.accounts, object(), [], orca, worktree="/checkouts/app",
                                loop_command=command, clock=clock)
        error = io.StringIO()
        with redirect_stderr(error):
            clock.now += 15
            supervisor.tick()
        self.assertLess(clock.now - checked_at, LOOP_DOWN_AFTER)
        self.assertLessEqual(clock.now - exit_record["exited_at"], LOOP_DOWN_AFTER)
        self.assertIn(f"{clock.now - exit_record['exited_at']:.0f}s after that exit", error.getvalue())
        self.assertEqual([fields for name, fields in orca.calls if name == "send_text"],
                         [{"terminal": "term_loop", "text": command}])
        self.assertEqual([fields for name, fields in orca.calls if name == "open_terminal"], [])
        self.assertNotIn(("close_terminal", {"terminal": "term_loop"}), orca.calls)
        self.assertEqual(sum(title == "fleet loop" for title in orca.titles.values()), 1)

        delivered = []
        mail_job(orca, self.accounts.path, delivered.append, [self.project])()
        drain_relays()
        replies = [fields for name, fields in orca.calls if name == "reply"]
        self.assertEqual([fields["message_id"] for fields in replies], ["msg_q"])
        self.assertIn("use main", replies[0]["body"])
        self.assertFalse(any("undeliverable reply" in line and "dropped" in line for line in delivered))
        self.assertFalse(any("its sender is gone" in line for line in delivered))
