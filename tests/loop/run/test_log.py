from dataclasses import replace
from functools import partial
from unittest.mock import patch

from fleet.accounts.pick import pick_seat
from fleet.loop.decide import Action
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.log import LoopLog
from fleet.loop.run.runner_host import DIRTY_CHECKOUT, GIT_FAILED, GIT_STEPS, TIME_LIMIT
from fleet.loop.run.actions import Seat
from fleet.loop.run.seating import coders
from fleet.store.accounts import AccountKey, AccountUsage, UsageReading, UsageWindow
from tests.store.test_events import logged

from .support import MACHINE, ROUTE, LoopCase, row


TIMEOUT = "tracking GET issues: HTTP Error 504: issue read timed out waiting for "


class DecisionLogTest(LoopCase):
    def test_failed_job_logs_the_exception_class_and_message(self):
        self.loop.log_actions = LoopLog(self.dir).actions
        self.tracking.rows = []
        cases = (
            (7, TrackingError("tracking GET issues: timed out"), True,
             "TrackingError: tracking GET issues: timed out"),
            (8, TrackingError("tracking GET issues: timed out\n/private/worktree"), False,
             "TrackingError: message omitted"),
            *((issue, TrackingError(f"{TIMEOUT}{wait}"), True, f"TrackingError: {TIMEOUT}{wait}")
              for issue, wait in ((9, "a handler"), (10, "issue details and links (#10)"),
                                  (11, "issue details and links or comments (#11)"), (12, "comments (#12)"))),
            *((issue, TrackingError(f"{TIMEOUT}{wait}"), True, "TrackingError: message omitted")
              for issue, wait in ((13, "comments (#13) /private/worktree"), (14, "/private/worktree"),
                                  (15, "a handler\n/private/worktree"))),
            (16, TrackingError("tracking GET issues: HTTP Error 504: /private/worktree"), True,
             "TrackingError: message omitted"),
        )

        def fail(error):
            raise error

        for issue, error, retry, _ in cases:
            report = {"repository": self.project.repository, "issue": issue, "kind": "verdict stop", "role": "reviewer"}
            key = (self.project.repository, "verdict stop", issue, "reviewer")
            self.assertTrue(self.jobs.submit(key, partial(fail, error), report=report, retry=retry))
            self.jobs.join(key, 5)
        self.check()

        [path] = (self.dir / "loop-logs").glob("*.log")
        lines = path.read_text().splitlines()
        for issue, _, _, expected in cases:
            prefix = f"{self.project.repository}#{issue} verdict stop reviewer: failed: "
            self.assertEqual([line.split(prefix, 1)[1] for line in lines if prefix in line], [expected])
        self.assertNotIn("/private/worktree", "\n".join(lines))

    def test_full_suite_lines_keep_known_safe_reasons_and_omit_everything_else(self):
        private = ('{"password":"demo42"}', "access_token=demo42", 'password="two words"', "--api-key demo42",
                   "Authorization: Bearer abc.def", "https://example.com/api/runner", "/private/checkout/fleet.toml",
                   "ops" + "@" + "example.com", "term_example-pane", "tracking GET issues: private diagnostic")
        safe = ("the runner process stopped without a result", "the command could not run (exit 2)",
                "the command exited 3 without a valid result file", "the command exited 1 but its result lists 0 red files",
                "the runner checkout is missing", "the runner checkout was still occupied at the deadline",
                "the runner did not stop after its time limit", "the reservation expired before the runner started",
                "hosts.wsl.environment must name a paired Orca environment")
        cases = (
            *(((kind, f"failed: OSError: {text}", "OSError"), "failed: OSError: message omitted")
              for text in private for kind in ("full suite", "runner wake", "not-run alert", "bug filing")),
            *((("full suite", f"not run abc1234: {text}", None), "not run abc1234") for text in private),
            *((("full suite", f"waiting: runner host unreachable: {text}", None), "waiting: runner host unreachable")
              for text in private),
            *((("full suite", f"not run abc1234: {text}", None), f"not run abc1234: {text}") for text in safe),
            *((("full suite", f"failed: OrcaError: {text}", "OrcaError"), f"failed: OrcaError: {text}") for text in safe),
            (("full suite", "not run abc1234: the runner host is unreachable: ssh failed for /private/key", None),
             "not run abc1234: the runner host is unreachable"),
            (("runner wake", "failed: RunnerWakeError: no orchestrator registered; 2 wakes pending", "RunnerWakeError"),
             "failed: RunnerWakeError: no orchestrator registered; 2 wakes pending"),
            (("full suite", "failed: TrackingError: tracking GET issues: timed out", "TrackingError"),
             "failed: TrackingError: tracking GET issues: timed out"),
            (("full suite", "running abc1234", None), "running abc1234"),
            (("full suite", "pass abc1234", None), "pass abc1234"),
            (("full suite", "fail abc1234", None), "fail abc1234"),
            (("full suite", "confirming abc1234", None), "confirming abc1234"),
            (("full suite", "waiting: runner is still occupied by abc1234", None), "waiting: runner is still occupied"),
            (("full suite", "waiting: the previous full-suite report is awaiting filing admission", None),
             "waiting: the previous full-suite report is awaiting filing admission"),
            (("verdict stop", "not run abc1234: the command could not run (exit 2)", None), "state details omitted"),
            (("full suite", "not run abc1234: the runner host is unreachable: first private\nsecond private", None),
             "not run abc1234: the runner host is unreachable"),
            (("full suite", "not run abc1234: first private\nsecond private", None), "not run abc1234"),
            (("full suite", "running abc1234\nfirst private", None), "running abc1234"),
            (("full suite", "not run abc1234: could not start git: first private", None), "not run abc1234"),
            *((("full suite", f"not run abc1234: {reason}", None), f"not run abc1234: {reason}")
              for reason in (DIRTY_CHECKOUT, TIME_LIMIT.format(60), *(GIT_FAILED.format(step) for step in GIT_STEPS))),
        )
        record = {"repository": self.project.repository, "issue": 0, "role": "loop"}
        LoopLog(self.dir).actions([record | {"kind": kind, "state": state, "error_class": error_class}
                                   for (kind, state, error_class), _ in cases])
        [path] = (self.dir / "loop-logs").glob("*.log")
        lines = path.read_text().splitlines()[1:]
        self.assertEqual([line.split(": ", 1)[1] for line in lines], [expected for _, expected in cases])
        for text in ("demo42", "two words", "abc.def", "example.com", "/private", "term_example", "private diagnostic",
                     "first private", "second private"):
            self.assertNotIn(text, "\n".join(lines))

    def test_log_keeps_safe_producer_reasons_and_removes_private_values(self):
        cases = (
            ("waking", "waking"),
            ("ticket changed", "ticket changed"),
            ("woke after 0 seconds parked", "woke after 0 seconds parked"),
            ("woke after 123 seconds parked", "woke after 123 seconds parked"),
            ("started cold after 480 seconds parked", "started cold after 480 seconds parked"),
            ("woke after private-account seconds parked", "state details omitted"),
            ("wake cancelled: former lease no longer owns the round",
             "wake cancelled: former lease no longer owns the round"),
            ("wake cancelled: parking window elapsed", "wake cancelled: parking window elapsed"),
            ("wake cancelled: task branch moved", "wake cancelled: task branch moved"),
            ("wake cancelled: terminal gone", "wake cancelled: terminal gone"),
            ("needs a decision: the claim is on private-host, off the loop host, where a goal-first agent cannot start",
             "needs a decision: the claim is off the loop host, where a goal-first agent cannot start"),
            ("skipped: /private/worktree is inside the checkout at /private/checkout",
             "skipped: worktree is inside the checkout"),
            ("waiting: tier has no configured routes", "waiting: tier has no configured routes"),
            ("waiting: tier has no Claude route", "waiting: tier has no Claude route"),
            ("waiting: the claimed seat: tier has no configured routes",
             "waiting: the claimed seat: tier has no configured routes"),
            ("waiting: no recorded author for the reviewed head", "waiting: no recorded author for the reviewed head"),
            ("resting: private-account; no recorded author for the reviewed head",
             "resting: no recorded author for the reviewed head"),
            ("waiting: codex/model/medium: private-account; tier has no Claude route",
             "waiting: tier has no Claude route"),
            ("queued: sign-in required, to private-account", "queued: sign-in required"),
            ("failed: mail state could not be confirmed", "failed: mail state could not be confirmed"),
            ("failed: RuntimeError: private-diagnostic", "failed"),
            ("started: private-window 100%, to private-account", "started: quota exhausted"),
            ("waiting: unreachable; codex/model/medium: no free sessions", "waiting: unreachable; no free sessions"),
            ("moving: usage-limit stop on the session", "moving: usage-limit stop on the session"),
            ("resting: private-account: one session at 5-hour 87% >= 85%; codex/model/medium: no free sessions",
             "resting: one session at a usage threshold; no free sessions"),
            ("moving: private-account: one session at 5-hour 87% >= 85%", "moving: one session at a usage threshold"),
            ("handoff due: private-account: 5-hour 98% >= 98%", "handoff due: usage near the limit"),
            ("waiting: codex/model/medium: private-note 100%", "waiting"),
            ("started; coders codex 2, claude private-account", "started"),
        )
        now = self.clock.now
        seat = AccountUsage(AccountKey("mac", "codex", "private-account"), True, None, (), now, now, False, None)
        tiers = {"normal": [ROUTE, "claude/opus/medium"]}

        def waiting(*accounts, **options):
            pick = pick_seat("normal", options.pop("kind", "backend"), options.pop("role", "coder"),
                             options.pop("tiers", {"normal": [ROUTE]}), accounts, self.leases(), now=now, **options)
            self.assertIsNone(pick.route)
            return "; ".join(pick.wait_reasons)

        full = replace(seat, windows=(UsageWindow("session", 100, None),))
        held = replace(seat, key=AccountKey("mac", "codex", "private-held"), quota_until=now + 100)
        signed_out = replace(seat, key=AccountKey("mac", "codex", "private-signed-out"), reason="sign-in required")
        timeout = replace(seat, reason="host probe timed out (last good probe: 2026-12-15 01:30:00 UTC)")
        cases += (
            ("waiting: " + waiting(timeout), "waiting: host probe timed out"),
            ("waiting: " + waiting(full, held, signed_out), "waiting: quota exhausted; quota hold; sign-in required"),
            ("waiting: " + waiting(held, signed_out, tiers=tiers),
             "waiting: quota hold; sign-in required; no configured account"),
            ("waiting: the claimed seat: " + waiting(seat, limits={"private-account": {"sessions": 0}}),
             "waiting: the claimed seat: no free sessions"),
            ("waiting: " + waiting(replace(seat, reason="unreachable")), "waiting: unreachable"),
            ("waiting: " + waiting(seat, role="advisor", coder_route=ROUTE), "waiting: same model as the coder"),
            ("waiting: " + waiting(), "waiting: no configured account"),
            ("waiting: " + waiting(replace(seat, available=False)), "waiting: account unavailable"),
            ("waiting: " + waiting(replace(seat, windows=(UsageWindow("Opus · Weekly", 20, None),))),
             "waiting: usage source unavailable"),
            ("waiting: " + waiting(replace(seat, stale=True)), "waiting: usage stale"),
            ("waiting: " + waiting(replace(seat, observed_at=now - 2400)), "waiting: usage read failing"),
            ("waiting: " + waiting(replace(seat, failure="private-diagnostic")), "waiting: usage read failed"),
            ("waiting: " + waiting(seat, limits={"private-account": {"capacity": 1, "weights": {
                ROUTE.split("/", 1)[1]: 2,
            }}}), "waiting: capacity used"),
            ("waiting: " + waiting(seat, kind="UI", override=ROUTE), "waiting: UI requires a Claude route"),
        )
        hot = replace(seat, windows=(UsageWindow("private-window, private-detail weekly", 96, None),))
        self.open_lease(age=60, account="private-account")
        for rule, expected in (
            ({"stop": {"weekly": 95}}, "stopped at a usage threshold"),
            ({"model_stop": {ROUTE.split("/")[1]: {"weekly": 95}}}, "stopped at a usage threshold"),
            ({"one_session": {"weekly": 95}}, "one session at a usage threshold"),
        ):
            cases += (("waiting: " + waiting(hot, limits={"private-account": rule}), f"waiting: {expected}"),)
        split = coders(Action("start", 7, "coder", 0, "normal"), "started",
                       Seat("mac", "private-account", ROUTE, "normal", receipt=((("codex", 1), ("claude", 0)), None)))
        cases += (("started" + split, "started; coders codex 1, claude 0"),)

        log = LoopLog(self.dir)
        record = {"repository": self.project.repository, "issue": 7, "kind": "start", "role": "coder"}
        log.actions([record | {"state": state} for state, _ in cases])
        [path] = (self.dir / "loop-logs").glob("*.log")
        prefix = f"{self.project.repository}#7 start coder: "
        self.assertEqual(
            [line.split(prefix, 1)[1] for line in path.read_text().splitlines()[1:]],
            [expected for _, expected in cases],
        )

    def test_switch_log_keeps_the_reason_while_waiting_and_when_a_seat_frees(self):
        self.loop.log_actions = LoopLog(self.dir).actions
        self.tracking.rows = [row(1, status="In Progress")]
        self.open_lease(age=60)
        now = self.clock.now
        current = AccountKey("mac", "codex", "acct-mac")
        replacement = AccountKey("mac", "codex", "acct-mac-2")
        self.accounts.record_quota_hold(current, resets_at=now + 600, now=now)
        self.accounts.record_pass({replacement: UsageReading(now, (UsageWindow("session", 100, None),))},
                                  now=now, roster=(current, replacement))
        self.check()
        self.clock.now += 61
        self.accounts.record_pass({replacement: UsageReading(self.clock.now, ())},
                                  now=self.clock.now, roster=(current, replacement))
        self.check()
        self.check()

        [path] = (self.dir / "loop-logs").glob("*.log")
        prefix = f"{self.project.repository}#1 switch coder: "
        self.assertEqual(
            [line.split(prefix, 1)[1] for line in path.read_text().splitlines() if prefix in line],
            ["waiting: quota hold; quota hold; quota exhausted", "queued", "started: quota hold"],
        )

    def test_threshold_moves_and_last_calls_keep_reasons_in_the_log(self):
        self.loop.log_actions = LoopLog(self.dir).actions
        self.tracking.rows = [row(1, status="In Progress"), row(2, status="In Progress")]
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"one_session": {"session": 85}}}}
        self.open_lease(issue=1, age=120)
        self.open_lease(issue=2, age=60)
        now = self.clock.now
        current = AccountKey("mac", "codex", "acct-mac")
        self.accounts.record_pass({current: UsageReading(now, (UsageWindow("session", 99, None),))}, now=now)
        self.check()
        self.clock.now += 61
        replacement = AccountKey("mac", "codex", "acct-mac-2")
        self.accounts.record_pass({replacement: UsageReading(self.clock.now, ())},
                                  now=self.clock.now, roster=(current, replacement))
        self.check()

        [path] = (self.dir / "loop-logs").glob("*.log")
        lines = path.read_text().splitlines()
        move = f"{self.project.repository}#2 move coder: "
        self.assertEqual(
            [line.split(move, 1)[1] for line in lines if move in line],
            ["resting: one session at a usage threshold; one session at a usage threshold",
             "moving: one session at a usage threshold"],
        )
        self.assertTrue(any(line.endswith(f"{self.project.repository}#1 last call coder: handoff due: usage near the limit")
                            for line in lines))
        self.assertNotIn("acct-mac", "\n".join(lines))

    def test_each_check_persists_action_states_with_safe_reasons(self):
        self.loop.log_actions = LoopLog(self.dir).actions
        self.tracking.rows = []
        record = {"repository": self.project.repository, "issue": 7, "kind": "prompt", "role": "coder"}
        states = [
            record | {"state": "skipped: host down"},
            record | {"kind": "switch", "state": "started: limit, to private-seat", "account": "private-seat"},
            record | {"kind": "pull", "state": "failed: fetch: private-key\nraw terminal output"},
        ]
        with patch.object(self.jobs, "take_results", side_effect=[states.copy(), states.copy()]):
            self.check()
            self.check()
        [path] = (self.dir / "loop-logs").glob("*.log")
        contents = path.read_text()
        for action in ("prompt coder: skipped: host down", "switch coder: started", "pull coder: failed: fetch"):
            self.assertEqual(contents.count(f"{self.project.repository}#7 {action}\n"), 2)
        for private in ("private-seat", "private-key", "raw terminal output"):
            self.assertNotIn(private, contents)

    def test_a_loop_start_keeps_its_existing_event_text(self):
        self.check()
        [event] = logged(self.project.database)
        self.assertEqual((event[2], event[6]), ("started", ""))
