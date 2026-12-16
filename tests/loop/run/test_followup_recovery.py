from unittest.mock import patch

from fleet.loop.run.custody import saved_intent, worker_request, worker_start_key

from . import test_launch_custody, test_recovered_brief
from .support import MACHINE, LoopCase
from .test_followups import BODY, GRANT, ruling
from .test_landing import LandingCase
from .test_unprovable_pane import LostReceipt

WITHDRAWN = "Ruling: stop the fix."
LATER = "2026-12-10T12:00:00Z"


class LostLaunchTest(LoopCase):
    orca_type = LostReceipt

    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "goal_first": ["codex"]}
        self.row = self.tracking.rows[0]
        self.row["body"], self.row["comments"] = BODY, [ruling(GRANT)]

    def withdraw(self):
        self.row["comments"] = [ruling(GRANT), ruling(WITHDRAWN, LATER, number=2)]

    def briefs(self):
        return [fields["brief"] for name, fields in self.orcas["mac"].calls if name == "start_worker"]

    def test_a_withdrawn_grant_is_never_replayed_from_a_lost_launch(self):
        self.check()
        self.assertIn(GRANT, self.briefs()[0])
        self.withdraw()
        for _ in range(5):
            self.clock.now += 901
            self.check()
        self.assertEqual(len(self.briefs()), 1)
        self.assertEqual(len(self.orcas["mac"].workers), 1)
        self.assertEqual(self.leases(), [])
        [flag] = [flag for flag in self.check()["decisions"] if flag["issue"] == 1]
        self.assertEqual(flag["condition"], "unprovable-pane")

    def test_a_saved_grant_is_never_replayed_once_the_ticket_is_an_implementation(self):
        self.check()
        self.assertIn(GRANT, self.briefs()[0])
        self.withdraw()
        self.row["body"] = BODY.replace("Owned paths: none", "Owned paths: src/b.py")
        for _ in range(5):
            self.clock.now += 901
            self.check()
        self.assertEqual((len(self.briefs()), len(self.orcas["mac"].workers), self.leases()), (1, 1, []))

    def test_a_current_grant_is_still_replayed_once_under_the_same_request(self):
        self.check()
        self.orcas["mac"].show_terminal = lambda *args, **kwargs: {"terminal": {"connected": True}}
        self.clock.now += 61
        self.check()
        starts = [fields for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertEqual([len({start[key] for start in starts}) for key in ("request", "brief")], [1, 1])
        self.assertEqual((len(self.leases()), len(self.orcas["mac"].workers)), (1, 1))

    def test_a_launch_that_never_reached_orca_starts_over_with_the_current_brief(self):
        self.orcas["mac"].lost = True
        self.orcas["mac"].show_terminal = lambda *args, **kwargs: {"terminal": {"connected": True}}
        with patch("fleet.loop.run.actions.worktree_head", side_effect=RuntimeError("interrupted before saving HEAD")):
            self.check()
        self.assertEqual(self.orcas["mac"].workers, [])
        [request] = [fields["request"] for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertIs(self.accounts.check_state(worker_start_key(request))["result"]["prepare_base"], True)
        self.withdraw()
        for delay in (61, 121):
            self.assertEqual(self.orcas["mac"].workers, [])
            self.clock.now += delay
            self.check()
        [worker] = self.orcas["mac"].workers
        self.assertTrue(worker)
        brief = self.briefs()[-1]
        self.assertIn("This ticket is a read-only investigation", brief)
        self.assertNotIn("one approved follow-up", brief)


class RecoveredGrantTest(LandingCase):
    queue_conflict = test_launch_custody.RecoveredLaunchTest.queue_conflict
    store_worker_receipt = test_launch_custody.RecoveredLaunchTest.store_worker_receipt
    hold = test_recovered_brief.RecoveredBriefTest.hold
    saved_brief = None
    become_implementation = False

    def setUp(self):
        super().setUp()
        self.row = self.tracking.rows[0]
        self.row["body"] = "Stop when: Post a diagnosis.\nOwned paths: none\n" + self.row["body"]
        self.row["comments"] = [ruling(GRANT)]

    def lose(self, plant):
        seen = test_launch_custody.RecoveredLaunchTest.lose(self, plant)
        self.assertIn(GRANT, seen["brief"])
        if self.saved_brief:
            key = worker_start_key(worker_request(self.accounts, seen["request"]))
            saved = saved_intent(self.accounts, seen["request"])
            self.accounts.record_check(key, saved | {"brief": seen["brief"], "checked_at": saved["checked_at"] + 1})
        self.row["comments"] = [ruling(GRANT), ruling(WITHDRAWN, LATER, number=2)]
        if self.become_implementation:
            self.row["body"] = self.row["body"].replace("Owned paths: none", "Owned paths: src/b.py", 1)
        return seen

    def assert_recovered_read_only(self, sent):
        self.assertEqual(self.hold(("ctx_held", sent)), 1)
        [text] = [fields["text"] for name, fields in self.orcas["mac"].calls if name == "send_text"]
        self.assertIn("This ticket is a read-only investigation", text)
        self.assertNotIn("one approved follow-up", text)
        self.assertNotIn("fleet done --pushed", text)

    def test_a_session_that_already_has_the_withdrawn_grant_gets_the_current_limits(self):
        self.assert_recovered_read_only(True)

    def test_a_saved_grant_is_not_delivered_after_its_withdrawal(self):
        self.saved_brief = True
        self.assert_recovered_read_only(False)

    def assert_recovered_as_implementation(self, sent):
        self.become_implementation = True
        self.assertEqual(self.hold(("ctx_held", sent)), 1)
        [text] = [fields["text"] for name, fields in self.orcas["mac"].calls if name == "send_text"]
        self.assertIn("fleet done --pushed", text)
        self.assertNotIn("This ticket is", text)

    def test_a_session_with_an_old_grant_is_told_once_the_ticket_is_an_implementation(self):
        self.assert_recovered_as_implementation(True)

    def test_a_saved_grant_is_not_delivered_once_the_ticket_is_an_implementation(self):
        self.saved_brief = True
        self.assert_recovered_as_implementation(False)

    def test_a_session_whose_saved_grant_was_sent_gets_the_implementation_brief(self):
        self.saved_brief = True
        self.assert_recovered_as_implementation(True)
