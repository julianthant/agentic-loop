from unittest.mock import patch

from fleet.loop.run.log import LoopLog
from tests.store.test_events import logged

from .support import LoopCase


class DecisionLogTest(LoopCase):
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
        )
        log = LoopLog(self.dir)
        record = {"repository": self.project.repository, "issue": 7, "kind": "start", "role": "coder"}
        log.actions([record | {"state": state} for state, _ in cases])
        [path] = (self.dir / "loop-logs").glob("*.log")
        prefix = f"{self.project.repository}#7 start coder: "
        self.assertEqual(
            [line.split(prefix, 1)[1] for line in path.read_text().splitlines()[1:]],
            [expected for _, expected in cases],
        )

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
