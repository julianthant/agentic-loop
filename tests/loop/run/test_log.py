from dataclasses import replace
from functools import partial
from unittest.mock import patch

from fleet.accounts.pick import pick_seat
from fleet.loop.decide import Action
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.log import LoopLog
from fleet.orca import OrcaError
from fleet.loop.run.actions import Seat
from fleet.loop.run.seating import coders
from fleet.store.accounts import AccountKey, AccountUsage, UsageReading, UsageWindow
from tests.store.test_events import logged

from .support import MACHINE, ROUTE, LoopCase, row


CREDENTIAL_FORMS = ('stderr {"password":"demo42"} access_token=demo42 password="two words" '
                    "--api-key demo42 secret: 'two words'")
CREDENTIAL_MASKED = ('stderr {"password":<secret>} access_token=<secret> password=<secret> '
                     "--api-key <secret> secret: <secret>")


class DecisionLogTest(LoopCase):
    def test_failed_job_logs_the_exception_class_and_message(self):
        self.loop.log_actions = LoopLog(self.dir).actions
        self.tracking.rows = []
        suite, wake = ("full suite", "loop"), ("runner wake", "loop")
        cases = (
            (7, ("verdict stop", "reviewer"), TrackingError("tracking GET issues: timed out"), True,
             "TrackingError: tracking GET issues: timed out"),
            (8, ("verdict stop", "reviewer"), TrackingError("tracking GET issues: timed out\n/private/worktree"),
             False, "TrackingError: message omitted"),
            (9, ("verdict stop", "reviewer"), TrackingError("private diagnostic"), True,
             "TrackingError: message omitted"),
            (10, suite, TrackingError("tracking POST runner at http://127.0.0.1:8790/api/runner for ops" + "@"
                                      + "example.com with token FAKEtokenFAKEtokenFAKEtokenFAKEtoken in term_example-pane"),
             True, "TrackingError: tracking POST runner at <url> for <email> with token <secret> in <terminal>"),
            (11, suite, OSError("refused: Authorization: Bearer abc.def password=hunter2 api_key: k1"), True,
             "OSError: refused: Authorization: Bearer <secret> password=<secret> api_key: <secret>"),
            (12, wake, OSError("C:\\Users\\private\\checkout: " + "slow " * 80), True,
             "OSError: " + ("<path>: " + "slow " * 80)[:200] + "..."),
            (13, suite, TrackingError("tracking GET issues: timed out\n/private/worktree"), True,
             "TrackingError: tracking GET issues: timed out <path>"),
            (14, wake, OrcaError(CREDENTIAL_FORMS), True, f"OrcaError: {CREDENTIAL_MASKED}"),
        )

        def fail(error):
            raise error

        for issue, (kind, role), error, retry, _ in cases:
            report = {"repository": self.project.repository, "issue": issue, "kind": kind, "role": role}
            key = (self.project.repository, kind, issue, role)
            self.assertTrue(self.jobs.submit(key, partial(fail, error), report=report, retry=retry))
            self.jobs.join(key, 5)
        self.check()

        [path] = (self.dir / "loop-logs").glob("*.log")
        lines = path.read_text().splitlines()
        for issue, (kind, role), _, _, expected in cases:
            prefix = f"{self.project.repository}#{issue} {kind} {role}: failed: "
            self.assertEqual([line.split(prefix, 1)[1] for line in lines if prefix in line], [expected])
        for private in ("/private/worktree", "private diagnostic", "hunter2", "abc.def", "demo42", "words"):
            self.assertNotIn(private, "\n".join(lines))

    def test_full_suite_states_keep_their_outcome_and_a_redacted_reason(self):
        cases = (
            ("not run abc1234: the command could not run (exit 2)",
             "not run abc1234: the command could not run (exit 2)"),
            ("running abc1234", "running abc1234"),
            ("pass abc1234", "pass abc1234"),
            ("fail abc1234", "fail abc1234"),
            ("confirming abc1234", "confirming abc1234"),
            ("not run abc1234: the runner host is unreachable: ssh failed for /var/private/key",
             "not run abc1234: the runner host is unreachable: ssh failed for <path>"),
            ("waiting: runner is still occupied by abc1234", "waiting: runner is still occupied by abc1234"),
            ("waiting: runner host unreachable: refused at /var/private", "waiting: runner host unreachable: refused at <path>"),
            ("waiting: the previous full-suite report is awaiting filing admission",
             "waiting: the previous full-suite report is awaiting filing admission"),
            (f"waiting: runner host unreachable: {CREDENTIAL_FORMS}",
             f"waiting: runner host unreachable: {CREDENTIAL_MASKED}"),
            (f"not run abc1234: the runner host is unreachable: {CREDENTIAL_FORMS}",
             f"not run abc1234: the runner host is unreachable: {CREDENTIAL_MASKED}"),
        )
        log = LoopLog(self.dir)
        record = {"repository": self.project.repository, "issue": 0, "kind": "full suite", "role": "loop"}
        log.actions([record | {"state": state} for state, _ in cases])
        [path] = (self.dir / "loop-logs").glob("*.log")
        prefix = f"{self.project.repository}#0 full suite loop: "
        self.assertEqual(
            [line.split(prefix, 1)[1] for line in path.read_text().splitlines()[1:]],
            [expected for _, expected in cases],
        )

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
        cases += (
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
