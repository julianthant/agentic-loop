import io
import re
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from fleet.orca.fake import FakeOrca
from fleet.store import LeaseSession, open_project, seats
from fleet.store.accounts import AccountsStore
from fleet.tracking.supervise import LOOP_DOWN_AFTER, Supervisor
from fleet.tracking.supervise.code import record_loop_exit

REPO = "example-org/example-app"
PROJECTS = [{"repository": REPO, "staging_branch": "staging", "production_branch": "main"}]


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Orca(FakeOrca):
    def __init__(self):
        super().__init__()
        self.hidden = set()
        self.disconnected = set()

    def call(self, *args, timeout=None):
        self.record("call", args=args)
        rows = []
        for handle, title in self.titles.items():
            if handle in self.hidden:
                continue
            row = {"handle": handle, "title": title}
            if handle in self.disconnected:
                row["connected"] = False
            rows.append(row)
        return {"terminals": rows}

    def close_terminal(self, terminal):
        super().close_terminal(terminal)
        self.titles.pop(terminal, None)
        self.hidden.discard(terminal)


class Poller:
    def __init__(self):
        self.runs = {}
        self.pulls = {}
        self.pulls_stale = False
        self.stale = False

    def snapshot(self, repository):
        return {"runs": {"data": dict(self.runs), "stale": self.stale},
                "pulls": {"data": self.pulls, "stale": self.pulls_stale}}


def run(number, branch, conclusion, created, **fields):
    return {"id": number, "head_branch": branch, "event": "push", "status": "completed",
            "conclusion": conclusion, "created_at": created, "html_url": f"https://ci/{number}",
            "run_attempt": 1} | fields


class SupervisorCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.accounts = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.database = Path(directory.name) / "project.sqlite3"
        with open_project(self.database):
            pass
        self.accounts.reservations(seats.serve, [self.database])
        self.orca = Orca()
        self.poller = Poller()
        self.clock = Clock(1000.0)
        self.supervisor = Supervisor(self.accounts, self.poller, PROJECTS, self.orca,
                                     worktree="/checkouts/app", loop_command="fleet loop /checkouts/app",
                                     clock=self.clock)

    def tick(self, seconds=10):
        self.clock.now += seconds
        self.supervisor.tick()

    def loop_checked(self, at):
        self.accounts.record_check("loop", {"checked_at": at, "actions": [], "hosts_down": [],
                                            "next_check_at": at + 60})

    def calls(self, method):
        return [fields for name, fields in self.orca.calls if name == method]


class LoopTabTest(SupervisorCase):
    def test_a_replaced_tab_claimed_by_a_worker_is_left_open(self):
        with open_project(self.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession("ctx_worker", "term_old", "mac", "a", "codex/model/high", "normal"))
        record_loop_exit(self.accounts, self.clock.now, "term_old")
        with redirect_stderr(io.StringIO()) as errors:
            self.tick()
        self.assertIn("competing claim", errors.getvalue())
        self.assertEqual(self.calls("close_terminal"), [])

    def test_loop_outage_threshold_matches_the_page(self):
        ui = Path(__file__).resolve().parents[3] / "web/src/lib/panels.ts"
        match = re.search(r"^export const LOOP_DOWN_AFTER = (\d+)$", ui.read_text(), re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(int(match[1]), LOOP_DOWN_AFTER)

    def test_no_reopen_while_checks_are_fresh(self):
        for _ in range(20):
            self.loop_checked(self.clock.now)
            self.tick()
        self.assertEqual(self.calls("open_terminal"), [])

    def test_one_reopen_per_outage(self):
        self.loop_checked(self.clock.now)
        for _ in range(30):
            self.tick()
        self.assertEqual(self.calls("open_terminal"), [
            {"worktree": "/checkouts/app", "title": "fleet loop", "command": "fleet loop /checkouts/app"}])
        self.assertEqual(self.accounts.check_state("loop_tab")["result"]["outage"], 1000.0)

        self.loop_checked(self.clock.now)
        for _ in range(30):
            self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 2)

    def test_reopens_when_no_check_ever_ran_and_retries_a_failed_open(self):
        self.orca.fail_next("open_terminal")
        self.tick()
        self.tick()
        self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 2)

    def test_a_lost_record_after_the_open_adopts_the_tab(self):
        writes = self.accounts.record_check

        def lose_confirmation(kind, result):
            if kind == "loop_tab" and result["terminal"]:
                raise OSError("disk full")
            return writes(kind, result)

        self.accounts.record_check = lose_confirmation
        self.tick()
        self.accounts.record_check = writes
        self.tick()
        self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertEqual(self.accounts.check_state("loop_tab")["result"]["terminal"], "term_plain_1")

    def test_a_retried_open_never_adopts_an_earlier_outage_tab(self):
        self.tick()
        self.loop_checked(self.clock.now)
        self.orca.fail_next("open_terminal")
        self.tick(200)
        self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 3)
        self.assertEqual(self.accounts.check_state("loop_tab")["result"]["terminal"], "term_plain_2")

    def test_an_unconfirmed_open_with_no_tab_opens_again_but_not_while_orca_is_unreadable(self):
        self.orca.fail_next("open_terminal")
        self.tick()
        self.orca.fail_next("call")
        self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 2)

    def test_a_restarted_service_keeps_the_record(self):
        self.loop_checked(self.clock.now)
        self.tick(200)
        again = Supervisor(self.accounts, self.poller, PROJECTS, self.orca, worktree="/checkouts/app",
                           loop_command="fleet loop /checkouts/app", clock=self.clock)
        self.clock.now += 10
        again.tick()
        self.assertEqual(len(self.calls("open_terminal")), 1)

    def test_a_check_at_the_two_minute_mark_opens_no_tab(self):
        self.loop_checked(self.clock.now)
        self.tick(LOOP_DOWN_AFTER)
        self.assertEqual(self.calls("open_terminal"), [])
        self.assertEqual(self.calls("send_text"), [])

    def test_a_code_change_exit_restarts_the_same_tab_while_the_check_is_fresh(self):
        started = self.clock.now
        self.loop_checked(started)
        self.orca.titles["term_loop"] = "fleet loop"
        record_loop_exit(self.accounts, started, "term_loop")
        error = io.StringIO()
        with redirect_stderr(error):
            self.tick(15)
        self.assertLess(self.clock.now - started, LOOP_DOWN_AFTER)
        self.assertIn(f"{self.clock.now - started:.0f}s after that exit", error.getvalue())
        self.assertEqual(self.calls("send_text"),
                         [{"terminal": "term_loop", "text": "fleet loop /checkouts/app"}])
        self.assertEqual(self.calls("open_terminal"), [])
        self.assertNotIn(("close_terminal", {"terminal": "term_loop"}), self.orca.calls)
        self.assertEqual([title for title in self.orca.titles.values() if title == "fleet loop"], ["fleet loop"])
        with redirect_stderr(io.StringIO()):
            self.tick()
        self.assertEqual(len(self.calls("send_text")), 1)
        self.assertEqual(len(self.calls("open_terminal")), 0)

    def test_two_code_change_exits_leave_one_fleet_loop_tab(self):
        self.loop_checked(self.clock.now)
        self.orca.titles["term_loop"] = "fleet loop"
        record_loop_exit(self.accounts, self.clock.now, "term_loop")
        self.tick(15)
        record_loop_exit(self.accounts, self.clock.now, "term_loop")
        self.tick(10)
        self.assertEqual(self.calls("open_terminal"), [])
        self.assertEqual(len([call for call in self.calls("send_text") if call["terminal"] == "term_loop"]), 2)
        self.assertEqual(sum(title == "fleet loop" for title in self.orca.titles.values()), 1)

    def test_a_code_change_exit_without_a_listed_tab_opens_one_and_closes_the_exited_tab(self):
        self.loop_checked(self.clock.now)
        self.orca.titles["term_old"] = "fleet loop"
        self.orca.hidden.add("term_old")
        record_loop_exit(self.accounts, self.clock.now, "term_old")
        self.tick(15)
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertIn(("close_terminal", {"terminal": "term_old"}), self.orca.calls)
        self.assertNotIn("term_old", self.orca.titles)
        self.assertEqual(sum(title == "fleet loop" for title in self.orca.titles.values()), 1)

    def test_a_quiet_replacement_opens_one_tab_and_keeps_the_restart_mark(self):
        checked = self.clock.now
        self.loop_checked(checked)
        self.orca.titles["term_loop"] = "fleet loop"
        self.clock.now += 10
        exit_at = self.clock.now
        record_loop_exit(self.accounts, exit_at, "term_loop")
        with redirect_stderr(io.StringIO()):
            self.tick(15)
        self.assertLess(self.clock.now - checked, LOOP_DOWN_AFTER)
        self.assertEqual(self.calls("open_terminal"), [])
        self.assertEqual(self.calls("send_text"),
                         [{"terminal": "term_loop", "text": "fleet loop /checkouts/app"}])
        writes = []
        record_check = self.accounts.record_check

        def capture(kind, result):
            if kind == "loop_tab":
                writes.append(dict(result))
            return record_check(kind, result)

        self.accounts.record_check = capture
        later = io.StringIO()
        with redirect_stderr(later):
            self.tick(LOOP_DOWN_AFTER - (self.clock.now - checked) + 1)
            for _ in range(4):
                self.tick(10)
        self.assertNotIn("after that exit", later.getvalue())
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertEqual([row.get("restarted_exit") for row in writes], [exit_at, exit_at])
        self.assertIsNone(writes[0]["terminal"])
        self.assertEqual(self.accounts.check_state("loop_tab")["result"]["restarted_exit"], exit_at)
        replacement = self.accounts.check_state("loop_tab")["result"]["terminal"]
        newer = self.clock.now
        record_loop_exit(self.accounts, newer, replacement)
        with redirect_stderr(io.StringIO()):
            self.tick(10)
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertEqual(self.calls("send_text")[-1],
                         {"terminal": replacement, "text": "fleet loop /checkouts/app"})
        self.assertEqual(self.accounts.check_state("loop_tab")["result"]["restarted_exit"], newer)
        self.assertEqual(sum(title == "fleet loop" for title in self.orca.titles.values()), 1)

    def test_a_disconnected_listed_tab_is_replaced_while_the_check_is_fresh(self):
        started = self.clock.now
        self.loop_checked(started)
        self.orca.titles["term_dead"] = "fleet loop"
        self.orca.disconnected.add("term_dead")
        record_loop_exit(self.accounts, started, "term_dead")
        writes = []
        record_check = self.accounts.record_check

        def capture(kind, result):
            if kind == "loop_tab":
                writes.append(dict(result))
            return record_check(kind, result)

        self.accounts.record_check = capture
        self.tick(15)
        self.assertLess(self.clock.now - started, LOOP_DOWN_AFTER)
        self.assertEqual(self.calls("send_text"), [])
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertIn(("close_terminal", {"terminal": "term_dead"}), self.orca.calls)
        self.assertEqual([row.get("restarted_exit") for row in writes], [started, started])
        self.assertIsNone(writes[0]["terminal"])
        self.assertEqual(self.accounts.check_state("loop_tab")["result"]["restarted_exit"], started)
        self.assertEqual(sum(title == "fleet loop" for title in self.orca.titles.values()), 1)
        self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertEqual(self.calls("send_text"), [])


class ReleaseWakeTest(SupervisorCase):
    def setUp(self):
        super().setUp()
        self.loop_checked(10**9)
        self.orca.titles["term_orch"] = "orchestrator"

    def wakes(self):
        return [fields["text"] for fields in self.calls("send_text") if fields["terminal"] == "term_orch"]

    def test_one_wake_per_red_run_and_none_for_its_rerun(self):
        self.poller.runs = {1: run(1, "staging", "failure", "2026-01-01T00:00:00Z")}
        self.tick()
        self.tick()
        self.poller.runs = {1: run(1, "staging", "failure", "2026-01-01T00:00:00Z", run_attempt=2)}
        self.tick()
        self.assertEqual(len(self.wakes()), 1)
        self.assertIn("https://ci/1", self.wakes()[0])
        listed = self.accounts.check_state("release_ci")["result"]["red"]
        self.assertEqual([(row["run"], row["branch"]) for row in listed], [(1, "staging")])

    def test_green_run_clears_the_list_and_a_new_red_run_wakes_again(self):
        self.poller.runs = {1: run(1, "main", "failure", "2026-01-01T00:00:00Z")}
        self.tick()
        self.poller.runs[2] = run(2, "main", "success", "2026-01-02T00:00:00Z")
        self.tick()
        self.assertEqual(self.accounts.check_state("release_ci")["result"]["red"], [])
        self.poller.runs[1] = run(1, "main", "failure", "2026-01-01T00:00:00Z", run_attempt=3)
        self.tick()
        self.poller.runs[3] = run(3, "main", "timed_out", "2026-01-03T00:00:00Z")
        self.tick()
        self.assertEqual(len(self.wakes()), 2)

    def test_ignores_pull_requests_cancelled_runs_and_other_branches(self):
        self.poller.runs = {
            1: run(1, "staging", "failure", "2026-01-01T00:00:00Z", event="pull_request"),
            2: run(2, "staging", "cancelled", "2026-01-02T00:00:00Z"),
            3: run(3, "feature", "failure", "2026-01-03T00:00:00Z"),
            4: run(4, "main", None, "2026-01-04T00:00:00Z", status="in_progress"),
        }
        self.tick()
        self.assertEqual(self.wakes(), [])

    def test_waits_for_the_orchestrator_tab_and_a_fresh_sample(self):
        del self.orca.titles["term_orch"]
        self.poller.runs = {1: run(1, "staging", "failure", "2026-01-01T00:00:00Z")}
        self.tick()
        self.orca.fail_next("call")
        self.orca.titles["term_orch"] = "orchestrator"
        self.tick()
        self.poller.stale = True
        self.tick()
        self.assertEqual(self.wakes(), [])
        self.assertEqual([row["woken"] for row in self.accounts.check_state("release_ci")["result"]["red"]],
                         [False])
        self.poller.stale = False
        self.tick()
        self.assertEqual(len(self.wakes()), 1)

    def test_a_failed_send_is_retried_once(self):
        self.poller.runs = {1: run(1, "staging", "failure", "2026-01-01T00:00:00Z")}
        self.orca.fail_next("send_text")
        self.tick()
        self.tick()
        self.tick()
        self.assertEqual(len(self.wakes()), 2)


class IsolationTest(SupervisorCase):
    def test_a_failed_reopen_does_not_stop_the_wake(self):
        self.orca.titles["term_orch"] = "orchestrator"
        self.orca.fail_next("open_terminal")
        self.poller.runs = {1: run(1, "staging", "failure", "2026-01-01T00:00:00Z")}
        self.tick()
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertEqual(len([f for f in self.calls("send_text") if f["terminal"] == "term_orch"]), 1)

if __name__ == "__main__":
    unittest.main()
