from fleet.execution import digest
from fleet.loop.run.actions import HostQuiet
from fleet.loop.run.execution import check_start, resume_allowed
from fleet.loop.run.inputs import TicketInfo
from fleet.store import execution, open_project, ticket_groups

from .support import LoopCase


class ProjectExecutionTest(LoopCase):
    def test_dispatch_and_deferred_resume_require_the_selected_assignment(self):
        plan = {"issues": [11, 12]}
        info = TicketInfo(11, "Add field", "backend", "feat/10-11-12-field", plan=plan)
        with open_project(self.project.database) as store:
            ticket_groups.reserve(store, plan)
            self.assertFalse(resume_allowed(store, 11))
            with self.assertRaises(HostQuiet):
                check_start(self.project, info, None)
            for revision, (mode, changes, allowed) in enumerate([
                ("running", [], False),
                ("running", [(11, digest(plan), True, 0)], True),
                ("paused", [], False),
                ("stopped", [], False),
                ("running", [(11, digest(plan), False, 0)], False),
                ("running", [(11, digest({"issues": [11]}), True, 0)], False),
            ]):
                with self.subTest(revision=revision):
                    self.assertTrue(execution.update(store, revision, mode, changes))
                    self.assertEqual(resume_allowed(store, 11), allowed)
                    if allowed:
                        check_start(self.project, info, None)
                    else:
                        with self.assertRaises(HostQuiet):
                            check_start(self.project, info, None)

    def test_stopped_project_requests_one_handoff_without_killing_the_coder(self):
        self.open_lease(age=10)
        with open_project(self.project.database) as store:
            self.assertTrue(execution.update(store, 0, "stopped", []))
        self.loop.paused = True
        self.check()
        self.assertFalse(any(name == "send_text" for name, _ in self.orcas["mac"].calls))
        self.loop.paused = False
        self.check()
        self.check()
        sent = [data["terminal"] for name, data in self.orcas["mac"].calls
                if name == "send_text" and "fleet done --project-handoff" in data["text"]]
        self.assertEqual(sent, ["term_old_1"])
        self.assertEqual([lease.issue for lease in self.leases()], [1])
