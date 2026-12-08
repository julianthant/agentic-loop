from unittest.mock import patch

from fleet.loop.run import rounds
from fleet.loop.run.custody import saved_intent
from fleet.orca.adapter import retry_id
from fleet.orca.launch import launch_dispatch
from fleet.store import open_project

from .test_landing import LandingCase


class RecoveredLaunchTest(LandingCase):
    def queue_conflict(self):
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs()
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("UPDATE tickets SET ci_rounds = 2")
        with patch("fleet.loop.run.dispatch.dispatch_seat", return_value="waiting: no seat"):
            self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_failed", []))

    def lose(self, plant):
        seen = {}

        def stop(*, before_start, request, operation=None, **_fields):
            before_start()
            seen["request"] = request
            seen["operation"] = operation
            plant(request, operation)
            raise RuntimeError("lost the launch response")

        with patch.object(self.orcas["mac"], "start_worker", stop):
            self.check()
        self.assertEqual(self.leases(), [])
        self.clock.now += 61
        return seen

    def calls(self, *prefix):
        return [fields["args"] for name, fields in self.orcas["mac"].calls
                if name == "call" and fields["args"][:len(prefix)] == prefix]

    def test_a_lost_goal_first_acceptance_recovers_one_lease_when_the_pull_request_closes(self):
        self.queue_conflict()
        self.loop.machine = {**self.loop.machine, "goal_first": ["codex"]}
        started = len(self.starts())

        def plant(request, operation):
            self.orcas["mac"].launch_receipts[operation] = {
                "outcome": {"kind": "terminal", "handle": "term_recovered", "paneKey": "pane_recovered"},
                "prompt": {"outcome": "handed-to-terminal"},
            }

        seen = self.lose(plant)
        self.pr = None
        self.check()
        self.check()
        self.assertEqual(len(self.starts()), started)
        self.assertEqual(self.coders(), [])
        [lease] = self.leases()
        self.assertEqual((lease.role, lease.session.dispatch, lease.session.terminal),
                         ("coder", launch_dispatch(seen["request"]), "term_recovered"))
        self.assertEqual(self.ticket().state, "coding")
        self.assertEqual(self.ticket().ci_rounds, 2)
        intent = saved_intent(self.accounts, rounds.request_key(self.ticket()))
        self.assertEqual(intent["operation"], seen["operation"])
        self.assertRegex(intent["operation"], r"^\d{13}-[0-9a-f]{32}$")
        replay = self.calls("agent", "launch")[-1]
        self.assertEqual(replay[replay.index("--retry-launch") + 1], seen["operation"])

    def test_a_lost_paired_host_acceptance_recovers_one_lease_when_the_pull_request_changes_base(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            self.orcas["mac"].environment = "paired"
            self.orcas["mac"].request_receipts[("paired", retry_id(request))] = {
                "state": "completed", "method": "orchestration.workerStart",
                "receipt": {"dispatchId": "ctx_recovered",
                            "effects": [{"kind": "terminal", "role": "agent", "id": "term_recovered"}]},
            }

        seen = self.lose(plant)
        self.pr["baseRefName"] = "wrong-base"
        self.check()
        self.check()
        self.assertEqual((len(self.starts()), self.coders()), (started, []))
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.session.terminal, self.ticket().state, self.ticket().ci_rounds),
                         ("ctx_recovered", "term_recovered", "coding", 2))
        shown = self.calls("orchestration", "request-show")
        self.assertIn(retry_id(seen["request"]), [args[args.index("--request") + 1] for args in shown])
        self.assertTrue(any(args[args.index("--on") + 1] == "paired" for args in shown if "--on" in args))

    def test_a_pruned_request_show_keeps_the_reservation_when_the_pull_request_closes(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            self.orcas["mac"].request_receipts[(None, retry_id(request))] = {"state": "absent"}

        seen = self.lose(plant)
        self.pr = None
        self.check()
        intent = saved_intent(self.accounts, rounds.request_key(self.ticket()))
        self.assertEqual((len(self.starts()), self.leases(), self.ticket().ci_rounds), (started, [], 2))
        self.assertNotEqual(self.ticket().state, "ci_pending")
        self.assertIs(intent["prepare_base"], False)
        self.assertIn(retry_id(seen["request"]),
                      [args[args.index("--request") + 1] for args in self.calls("orchestration", "request-show")])

    def test_a_failed_worker_start_receipt_retires_the_conflict_when_the_pull_request_closes(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            self.orcas["mac"].request_receipts[(None, retry_id(request))] = {
                "state": "completed", "method": "orchestration.workerStart", "receipt": {"state": "failed"},
            }

        self.lose(plant)
        self.pr = None
        self.check()
        self.assertEqual(len(self.starts()), started)
        self.assertEqual(self.leases(), [])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_pending", 2))
        self.assertIsNone(saved_intent(self.accounts, rounds.request_key(self.ticket())))
