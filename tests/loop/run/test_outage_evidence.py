import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch

from fleet.loop.run import actions, harness
from fleet.loop.run.actions import AccountHeld, Seat, worker_start_key
from fleet.orca import Orca
from fleet.orca.adapter import OrcaError
from fleet.orca.fake import FakeOrca
from fleet.store.accounts import SIGN_IN_REQUIRED, UNREACHABLE, UsageReading

from tests.orca.support import Runner, ok, target
from tests.orca.test_worker_start import unobserved_start

from .support import MACHINE, ROUTE, LoopCase, row
from .test_admission import MAC

DISCOVERY = "account/read failed: workspace routing discovery timed out"
STREAM = "■ stream disconnected before completion: error sending request for url (https://chatgpt.com/)"


class AmbiguousOutage(FakeOrca):
    def start_worker(self, **fields):
        self.record("start_worker", request=fields["request"])
        fields["before_start"]()
        raise OrcaError(f"orchestration worker-start failed (exit 1): {DISCOVERY}", "start_outcome_unknown")


class LaunchCase(LoopCase):
    def launch(self, issue, orca):
        return actions.launch_worker(
            orca, self.accounts, MACHINE | {"limits": {"acct-mac": {"sessions": 1}}},
            Seat("mac", "acct-mac", ROUTE, "normal"), run="run_fleet", worktree="/w", brief="b", title=f"#{issue}",
            request=f"fleet:{issue}", occupant=(str(self.project.database), issue, "coder"),
        )

    def usage(self):
        return {row.key: row for row in self.accounts.list_accounts()}[MAC]


class LaunchOutageTest(LaunchCase):
    def test_a_provider_timeout_with_an_unknown_start_outcome_holds_the_account_and_keeps_the_seat(self):
        with self.assertRaises(OrcaError) as raised:
            self.launch(1, AmbiguousOutage())
        self.assertFalse(raised.exception.refused)
        self.assertEqual(self.usage().reason, UNREACHABLE)
        self.assertEqual(getattr(self.usage(), "unreachable_kind", None), "discovery timed out")
        issued = raised.exception.fleet_issued
        self.assertIsNotNone(self.accounts.check_state(worker_start_key(issued))["result"])
        later = time() + 5
        self.accounts.record_pass({MAC: UsageReading(later, ())}, now=later)
        self.assertTrue(self.usage().available, self.usage().reason)
        orca = FakeOrca()
        with self.assertRaises(AccountHeld):
            self.launch(2, orca)
        self.launch(1, orca)
        self.assertEqual([fields["request"] for name, fields in orca.calls if name == "start_worker"][-1], issued)
        self.assertEqual(len(orca.workers), 1)


class ScreenOccurrenceTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(1, status="In Progress")]
        self.open_lease(age=60)
        [self.lease] = self.leases()
        self.orca = self.orcas["mac"]
        self.start = self.clock.now

    def poll(self, offset, *lines):
        self.orca.screens[self.lease.session.terminal] = list(lines)
        self.clock.now = self.start + offset
        records = self.check()["actions"]
        return UNREACHABLE if any(record["kind"] == "switch" for record in records) else None

    def recover(self, offset):
        at = self.start + offset
        self.accounts.record_pass({MAC: UsageReading(at, ())}, now=at)

    def usage(self):
        return {row.key: row for row in self.accounts.list_accounts(now=self.start + 200)}[MAC]

    def reading_tail(self, during):
        read = self.orca.read_tail

        def read_tail(terminal, lines=50):
            tail = read(terminal, lines)
            during()
            return tail

        self.orca.read_tail = read_tail

    def test_an_error_older_than_a_good_reading_holds_nothing_now_or_on_the_next_poll(self):
        self.recover(105)
        self.assertIsNone(self.poll(100, "working", DISCOVERY))
        self.assertIsNone(self.poll(110, "working", DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_an_identical_error_after_recovery_and_a_clean_tail_is_a_new_occurrence(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(120, "working"))
        self.assertEqual(self.poll(130, DISCOVERY), UNREACHABLE)
        self.assertEqual(self.usage().reason, UNREACHABLE)

    def test_an_old_error_under_unrelated_output_stays_consumed_after_recovery(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(120, DISCOVERY, "unrelated output"))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_an_unreadable_tail_is_no_boundary_between_occurrences(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)

        def unreadable(terminal, lines=50):
            raise OrcaError("terminal read failed")

        self.orca.read_tail = unreadable
        self.assertIsNone(self.poll(120))
        del self.orca.read_tail
        self.assertIsNone(self.poll(130, DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_late_tail_read_does_not_reset_a_newer_consumed_occurrence(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(90, "working"))
        self.assertIsNone(self.poll(130, DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_real_error_read_after_a_newer_good_reading_in_the_same_sweep_holds_at_its_read_time(self):
        self.recover(110)
        self.reading_tail(lambda: setattr(self.clock, "now", self.start + 130))
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.assertEqual(self.usage().reason, UNREACHABLE)

    def test_a_delayed_clean_sample_does_not_reset_an_occurrence_seen_again_later(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(130, DISCOVERY))
        self.assertIsNone(self.poll(120, "working"))
        self.assertIsNone(self.poll(140, DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_second_visible_diagnostic_stays_consumed_when_the_first_scrolls_away(self):
        self.assertEqual(self.poll(100, DISCOVERY, STREAM), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(120, STREAM, "working"))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_good_reading_that_lands_between_the_tail_read_and_the_hold_wins(self):
        self.reading_tail(lambda: self.recover(135))
        self.assertIsNone(self.poll(130, DISCOVERY))
        self.assertIsNone(self.poll(140, DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_good_reading_after_a_sign_in_tail_read_wins(self):
        self.reading_tail(lambda: self.recover(135))
        self.poll(130, "Not logged in · Please run /login")
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_sign_in_screen_holds_from_its_read_time(self):
        self.poll(130, "Not logged in · Please run /login")
        self.assertEqual(self.usage().reason, SIGN_IN_REQUIRED)
        self.recover(131)
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_good_reading_published_while_the_tail_is_classified_wins(self):
        classify = harness.unreachable_lines

        def slow_classify(screen):
            self.recover(135)
            self.clock.now = self.start + 140
            return classify(screen)

        with patch.object(harness, "unreachable_lines", slow_classify):
            self.assertIsNone(self.poll(130, DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)


class QuotedDiagnosticTest(LaunchCase):
    def failing(self, message, code, refused):
        class Failing(FakeOrca):
            def start_worker(self, **fields):
                self.record("start_worker", request=fields["request"])
                fields["before_start"]()
                error = OrcaError(message, code)
                error.refused = refused
                raise error

        return Failing()

    def holds_nothing(self, message, code, *, refused=False):
        with self.assertRaises(OrcaError) as raised:
            self.launch(1, self.failing(message, code, refused))
        self.assertNotIsInstance(raised.exception, AccountHeld)
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_request_conflict_quoting_a_provider_diagnostic_holds_nothing(self):
        self.holds_nothing("orchestration worker-start failed (exit 1): request_mismatch: prior attempt said "
                           "Refresh failed: RPC timeout", "request_mismatch")

    def test_a_refused_request_conflict_quoting_a_provider_diagnostic_holds_nothing(self):
        self.holds_nothing("orchestration worker-start failed (exit 1): retry_not_replayable: prior attempt reported "
                           "Refresh failed: RPC timeout", "retry_not_replayable", refused=True)

    def test_an_unknown_outcome_quoting_a_provider_diagnostic_later_in_its_output_holds_nothing(self):
        self.holds_nothing("orchestration worker-start failed (exit 1): worker stalled; last output: "
                           "Refresh failed: RPC timeout", "start_outcome_unknown")


def refusal(code, message):
    return 1, json.dumps({"ok": False, "error": {"code": code, "message": message}})


def accounts_listing(active):
    return ok({"codex": {"activeAccountId": active}})


DISCOVERY_TAIL = ok({"terminal": {"tail": [f"Error: {DISCOVERY} (code -32603)", "$"]}})
STOPPED = {"dispatchId": "failed-dispatch", "state": "stopped", "processAction": "closed_agent_terminal"}


class AdapterLaunch(FakeOrca):
    def __init__(self, clock, replies, during_stop=None):
        super().__init__()
        self.clock, self.during_stop = clock, during_stop
        self.adapter = Orca(self.answer)
        self.runner = Runner(*replies)

    def answer(self, argv, timeout):
        if argv[1:3] == ["terminal", "close"]:
            self.clock.now += 40
            if self.during_stop:
                self.during_stop()
        return self.runner(argv, timeout)

    def start_worker(self, **fields):
        self.record("start_worker", request=fields["request"])
        names = ("worktree", "agent", "model", "effort", "brief", "title", "request", "run", "account", "before_start")
        return self.adapter.start_worker(**{name: fields[name] for name in names})


class Clock:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def sleep(self, seconds):
        pass


class AdapterEvidenceTest(LaunchCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock(time())
        self.base = self.clock.now
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        self.enterContext(patch("fleet.orca.failure.time", self.clock))
        self.enterContext(patch("fleet.loop.run.actions.time", self.clock.time))

    def launch_failing(self, *replies, during_stop=None):
        with self.assertRaises(OrcaError) as raised:
            self.launch(1, AdapterLaunch(self.clock, replies, during_stop))
        return raised.exception

    def good(self, offset):
        at = self.base + offset
        self.accounts.record_pass({MAC: UsageReading(at, ())}, now=at)

    def discovery_twice(self):
        return (accounts_listing("acct-mac"), unobserved_start(), DISCOVERY_TAIL, target(), ok(STOPPED),
                unobserved_start("second-dispatch", "second-pane"), DISCOVERY_TAIL, target("second-pane"),
                ok(STOPPED | {"dispatchId": "second-dispatch"}))

    def test_a_good_reading_committed_during_the_stop_outranks_the_older_tail(self):
        self.launch_failing(*self.discovery_twice(), during_stop=lambda: self.good(35))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_good_reading_committed_during_the_refusal_write_outranks_the_older_tail(self):
        note = actions.note_worker_refusal

        def committing(*args, **fields):
            self.good(35)
            return note(*args, **fields)

        with patch("fleet.loop.run.actions.note_worker_refusal", committing):
            self.assertTrue(self.launch_failing(*self.discovery_twice()).refused)
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_without_a_newer_reading_the_hold_dates_from_the_tail_read(self):
        self.launch_failing(*self.discovery_twice())
        self.assertEqual((self.usage().reason, self.usage().unreachable_kind), (UNREACHABLE, "discovery timed out"))
        self.good(20)
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_an_unconfirmed_stop_holds_the_account_and_keeps_the_reservation(self):
        error = self.launch_failing(accounts_listing("acct-mac"), unobserved_start(), DISCOVERY_TAIL, target(),
                          ok(STOPPED | {"state": "running"}))
        self.assertFalse(error.refused)
        self.assertEqual((self.usage().reason, self.usage().unreachable_kind), (UNREACHABLE, "discovery timed out"))
        self.assertIsNotNone(self.accounts.check_state(worker_start_key(error.fleet_issued))["result"])

    def test_a_request_conflict_quoting_a_sign_in_refusal_holds_nothing(self):
        error = self.launch_failing(accounts_listing("acct-mac"), refusal("retry_not_replayable", "prior attempt: Not signed in"))
        self.assertTrue(error.refused)
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_failed_restore_of_another_account_does_not_hold_the_requested_seat(self):
        self.launch_failing(accounts_listing("acct-other"), ok({}), accounts_listing("acct-mac"),
                  refusal("worktree_missing", "no worktree at /w"), refusal("internal", "Refresh failed: RPC timeout"))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_replayed_stop_receipt_without_a_time_holds_nothing(self):
        self.launch_failing(accounts_listing("acct-mac"), unobserved_start(), refusal("terminal_not_found", "gone"),
                  ok({"state": "completed", "method": "orchestration.workerStop", "receipt": STOPPED}),
                  refusal("worktree_missing", "no worktree at /w"))
        self.assertTrue(self.usage().available, self.usage().reason)


def unknown_outcome(message):
    return 1, json.dumps({"ok": True, "result": {"state": "outcome_unknown", "lastError": message, "dispatchId": "d"}})


class SignInEvidenceTest(AdapterEvidenceTest):
    def test_a_sign_in_code_from_account_select_does_not_hold_the_requested_seat(self):
        self.launch_failing(accounts_listing("acct-other"), refusal("sign_in_required", "Please log in"),
                            ok({}), accounts_listing("acct-other"))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_target_sign_in_with_an_unknown_outcome_holds_the_account_and_keeps_the_reservation(self):
        error = self.launch_failing(accounts_listing("acct-mac"), unknown_outcome("Not logged in. Please run /login"))
        self.assertFalse(error.refused)
        self.assertEqual(self.usage().reason, SIGN_IN_REQUIRED)
        self.assertIsNotNone(self.accounts.check_state(worker_start_key(error.fleet_issued))["result"])

    def test_a_good_reading_committed_during_the_sign_in_refusal_write_wins(self):
        note = actions.note_worker_refusal

        def committing(*args, **fields):
            self.good(35)
            return note(*args, **fields)

        with patch("fleet.loop.run.actions.note_worker_refusal", committing):
            error = self.launch_failing(accounts_listing("acct-mac"), refusal("sign_in_required", "Please log in"))
        self.assertTrue(error.refused)
        self.assertTrue(self.usage().available, self.usage().reason)
