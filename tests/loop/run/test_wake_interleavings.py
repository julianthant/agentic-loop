from itertools import product
from unittest.mock import Mock, patch

from fleet.loop.run import tells
from fleet.orca import OrcaError
from fleet.store import ProjectStore, open_project

from .parked import ParkedCase


class WakeInterleavingsTest(ParkedCase):
    def test_current_park_owns_each_wake_across_dispatch(self):
        changes = ("same", "different", "renew", "turn")
        timings = ("before claim", "after claim", "failed send")
        for issue, (change, timing) in enumerate(product(changes, timings), 1):
            with self.subTest(change=change, timing=timing):
                self.open_lease(age=0, issue=issue)
                with open_project(self.project.database, clock=self.clock) as store:
                    self.exercise(store, issue, change, timing)

    def exercise(self, store, issue, change, timing):
        dispatch, terminal = f"ctx_old_{issue}", f"term_old_{issue}"
        step = "Waiting on: operator"

        def lease():
            return next(row for row in store.list_leases() if row.issue == issue)

        def update(kind=None):
            store.update_lease(issue, "coder", dispatch=dispatch, terminal=terminal,
                               event={"kind": kind} if kind else None)

        def interleave():
            if change in ("same", "different"):
                store.note_step(issue, "coder", dispatch, terminal, step if change == "same" else "Waiting on: approval")
            else:
                update("prompt" if change == "turn" else None)

        store.note_step(issue, "coder", dispatch, terminal, step)
        update("stop")
        old = f"old-{issue}"
        store.open_question(old, dispatch)
        store.question_delivered(old, dispatch)
        snapshot = lease()
        claim = ProjectStore.claim_answer_prompt
        orca = Mock()

        def race(db, current):
            if timing == "before claim":
                interleave()
            token = claim(db, current)
            if timing == "after claim":
                self.assertIsNotNone(token)
                interleave()
            return token

        def fail(*args):
            interleave()
            raise OrcaError("failed send")

        with patch.object(ProjectStore, "claim_answer_prompt", race):
            if timing == "failed send":
                orca.send_text.side_effect = fail
                with self.assertRaises(OrcaError):
                    tells.prompt(orca, self.project, None, snapshot)
                orca.send_text.reset_mock(side_effect=True)
            else:
                tells.prompt(orca, self.project, None, snapshot)
                self.assertEqual(orca.send_text.call_count, int(change == "renew"))

        if change == "turn":
            update("stop")
        if change == "turn" or (change == "renew" and timing == "failed send"):
            tells.prompt(orca, self.project, None, lease())
        expected = int(change in ("renew", "turn"))
        self.assertEqual(orca.send_text.call_count, expected)
        for n in (1, 2):
            question = f"fresh-{issue}-{n}"
            store.open_question(question, dispatch)
            store.question_delivered(question, dispatch)
            tells.prompt(orca, self.project, None, lease())
            self.assertEqual(orca.send_text.call_count, expected + n)
            self.assertEqual(store.question_delivered(question, dispatch), 0)
            self.assertIsNone(store.claim_answer_prompt(lease()))
