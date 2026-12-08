from unittest.mock import patch

from fleet.loop.run.log import LoopLog
from tests.store.test_events import logged

from .support import LoopCase


class DecisionLogTest(LoopCase):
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
