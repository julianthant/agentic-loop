from unittest.mock import patch

from fleet.loop.run import rounds
from fleet.loop.run.custody import saved_intent
from fleet.orca.adapter import retry_id
from fleet.orca.failure import discovery_retry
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
                "accountId": "acct-mac",
                "outcome": {"kind": "terminal", "handle": "term_recovered", "paneKey": "pane_recovered"},
                "prompt": {"outcome": "handed-to-terminal"},
            }

        seen = self.lose(plant)
        self.assertIsNone(self.accounts.read_worker_environment("term_recovered"))
        self.pr = None
        self.check()
        self.check()
        self.assertEqual(len(self.starts()), started)
        self.assertEqual(self.coders(), [])
        [lease] = self.leases()
        self.assertEqual((lease.role, lease.session.dispatch, lease.session.terminal),
                         ("coder", launch_dispatch(seen["request"]), "term_recovered"))
        binding = self.accounts.read_worker_environment(lease.session.terminal)["values"]
        self.assertEqual(binding, {
            "FLEET_REPO": self.project.repository, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder",
            "FLEET_PROJECT": str(self.project.database.parent.parent), "FLEET_DB": str(self.project.database),
            "FLEET_DISPATCH_ID": lease.session.dispatch, "FLEET_RUN": "run_fleet",
        })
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
            self.store_worker_receipt(retry_id(request), "ctx_recovered", "term_recovered", host="paired")

        self.loop.local_host = "other"
        self.loop.machine = {**self.loop.machine, "accounts": {**self.loop.machine["accounts"], "local_host": "other"}}
        self.orcas["mac"].terminal_replies.append((0, self.progress.read_text(encoding="utf-8")))
        seen = self.lose(plant)
        self.assertFalse(any(name == "bind_worker_environment" for name, _ in self.orcas["mac"].calls))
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
        self.assertEqual([fields for name, fields in self.orcas["mac"].calls if name == "bind_worker_environment"], [{
            "terminal": "term_recovered", "values": {
                "FLEET_REPO": self.project.repository, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder",
                "FLEET_PROJECT": str(self.worktree), "FLEET_DB": "", "FLEET_API_URL": self.tracking.url,
                "FLEET_DISPATCH_ID": "ctx_recovered",
            },
        }])

    def store_worker_receipt(self, request, dispatch, terminal, *, account="acct-mac", host=None, **outcome):
        self.orcas["mac"].request_receipts[(host, request)] = {
            "state": "completed", "method": "orchestration.workerStart",
            "receipt": {"dispatchId": dispatch, "accountId": account, **outcome,
                        "effects": [{"kind": "terminal", "action": "created", "role": "agent", "id": terminal}]},
        }

    def test_a_lost_discovery_retry_acceptance_leases_the_retry_when_the_pull_request_closes(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            original = retry_id(request)
            self.store_worker_receipt(original, "ctx_stopped", "term_stopped",
                                      state="outcome_unknown", turnStart="unobserved")
            self.store_worker_receipt(discovery_retry(original), "ctx_retry", "term_retry")

        seen = self.lose(plant)
        original = retry_id(seen["request"])
        retry = discovery_retry(original)
        self.pr = None
        self.check()
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.session.terminal), ("ctx_retry", "term_retry"))
        self.assertEqual((len(self.starts()), self.ticket().state, self.ticket().ci_rounds), (started, "coding", 2))
        requests = self.calls("orchestration", "request-show")
        self.assertIn(("orchestration", "request-show", "--request", original, "--full"), requests)
        self.assertIn(("orchestration", "request-show", "--request", retry, "--full"), requests)

    def test_an_unobserved_discovery_start_with_no_retry_receipt_stays_reserved(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_unobserved", "term_unobserved",
                                      state="outcome_unknown", turnStart="unobserved")

        self.lose(plant)
        self.pr = None
        self.check()
        self.assertEqual((len(self.starts()), self.leases(), self.ticket().state), (started, [], "ci_failed"))
        self.assertIsNotNone(saved_intent(self.accounts, rounds.request_key(self.ticket())))

    def test_a_lost_misrouted_acceptance_stays_reserved_until_stopped(self):
        self.queue_conflict()
        started = len(self.starts())
        orca = self.orcas["mac"]

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_misrouted", "term_misrouted", account="other-account")
            orca.workers.append({"dispatchId": "ctx_misrouted", "terminal": "term_misrouted",
                                 "run": "run_fleet", "state": "ready"})

        self.lose(plant)
        self.pr = None
        orca.fail_next("stop_worker", code="runtime_timeout")
        self.check()
        self.assertEqual(self.leases(), [])
        self.assertIsNotNone(saved_intent(self.accounts, rounds.request_key(self.ticket())))
        self.assertIsNone(self.accounts.read_worker_environment("term_misrouted"))
        self.clock.now += 121
        self.check()
        self.assertEqual([fields for name, fields in orca.calls
                          if name == "stop_worker" and fields["dispatch"] == "ctx_misrouted"], [
            {"dispatch": "ctx_misrouted", "terminal": "term_misrouted"},
            {"dispatch": "ctx_misrouted", "terminal": "term_misrouted"},
        ])
        self.assertEqual((len(self.starts()), self.leases(), self.ticket().state), (started, [], "ci_pending"))
        self.assertIsNone(saved_intent(self.accounts, rounds.request_key(self.ticket())))
        mismatch = self.accounts.check_state("account_mismatch:ctx_misrouted")["result"]
        self.assertEqual(mismatch["ran_on"], "other-account")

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
