from pathlib import Path
from unittest.mock import patch

from fleet.loop.run import rounds
from fleet.loop.run.custody import saved_intent
from fleet.orca.adapter import retry_id
from fleet.orca.failure import discovery_retry
from fleet.orca.worker_environment import write_environment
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

        def stop(*, before_start, request, brief, operation=None, **_fields):
            before_start()
            seen.update(request=request, operation=operation, brief=brief)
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

    def assert_goal_first_stays_reserved(self, plant):
        self.queue_conflict()
        self.loop.machine = {**self.loop.machine, "goal_first": ["codex"]}
        started = len(self.starts())
        seen = self.lose(plant)
        workers = list(self.orcas["mac"].workers)
        self.pr = None
        self.check()
        self.check()
        self.assertEqual(self.calls("agent", "launch"), [])
        self.assertEqual(self.orcas["mac"].workers, workers)
        self.assertEqual((len(self.starts()), self.coders(), self.leases()), (started, [], []))
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_failed", 2))
        intent = saved_intent(self.accounts, rounds.request_key(self.ticket()))
        self.assertEqual(intent["operation"], seen["operation"])
        self.assertRegex(intent["operation"], r"^\d{13}-[0-9a-f]{32}$")

    def test_a_goal_first_stop_before_submission_launches_nothing_when_the_pull_request_closes(self):
        self.assert_goal_first_stays_reserved(lambda _request, _operation: None)

    def test_a_lost_goal_first_acceptance_stays_reserved_when_the_pull_request_closes(self):
        def plant(_request, operation):
            self.orcas["mac"].launch_receipts[operation] = {
                "accountId": "acct-mac",
                "outcome": {"kind": "terminal", "handle": "term_goal", "paneKey": "pane_goal"},
                "prompt": {"outcome": "handed-to-terminal"},
            }

        self.assert_goal_first_stays_reserved(plant)

    def test_an_unresolved_goal_first_launch_escalates_after_a_bounded_wait(self):
        self.queue_conflict()
        self.loop.machine = {**self.loop.machine, "goal_first": ["codex"]}
        self.lose(lambda _request, _operation: None)
        self.check()
        self.assertEqual(self.loop.launch_holds, {})
        self.clock.now += rounds.LAUNCH_HOLD_SECONDS
        self.check()
        (flag,) = self.loop.launch_holds.values()
        self.assertEqual((flag["condition"], flag["issue"]), ("launch-hold", self.ticket().issue))
        self.assertEqual(self.calls("agent", "launch"), [])
        self.assertEqual((self.coders(), self.leases()), ([], []))

    def brief_after_binding(self):
        seen = []
        orca = self.orcas["mac"]
        send = orca.send_text

        def wrapped(terminal, text):
            seen.append((self.accounts.read_worker_environment(terminal), text))
            return send(terminal, text)

        orca.send_text = wrapped
        return seen

    def change_the_ticket_during_recovery(self, *, stop_fails):
        self.queue_conflict()
        orca = self.orcas["mac"]

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_unleased", "term_unleased")

        seen = self.lose(plant)

        def change(*_args, **_kwargs):
            with open_project(self.project.database) as store, store._transaction(immediate=True):
                store._connection.execute("UPDATE tickets SET ci_rounds = 3, updated_at = updated_at + 1")

        if stop_fails:
            orca.fail_next("stop_worker", code="runtime_timeout")
        with patch("fleet.loop.run.custody.publish_environment", change):
            self.check()
        self.assertEqual(self.leases(), [])
        self.assertIn(("stop_worker", {"dispatch": "ctx_unleased", "terminal": "term_unleased"}), orca.calls)
        [worker] = [row for row in orca.workers if row["dispatchId"] == "ctx_unleased"]
        return worker["state"], saved_intent(self.accounts, seen["request"])

    def test_a_recovered_coder_is_stopped_when_the_ticket_changes_during_recovery(self):
        self.assertEqual(self.change_the_ticket_during_recovery(stop_fails=False), ("stopped", None))

    def test_a_recovered_coder_keeps_its_seat_when_its_stop_is_unconfirmed(self):
        state, intent = self.change_the_ticket_during_recovery(stop_fails=True)
        self.assertEqual(state, "ready")
        self.assertIsNotNone(intent)

    def test_a_lost_paired_host_acceptance_recovers_one_lease_when_the_pull_request_changes_base(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            self.orcas["mac"].environment = "paired"
            self.store_worker_receipt(retry_id(request), "ctx_recovered", "term_recovered", host="paired")

        self.loop.local_host = "other"
        self.loop.machine = {**self.loop.machine, "accounts": {**self.loop.machine["accounts"], "local_host": "other"}}
        self.orcas["mac"].terminal_replies.append((0, "progress at launch"))
        seen = self.lose(plant)
        self.assertIn("Progress from the previous round:\nprogress at launch", seen["brief"])
        self.assertFalse(any(name == "bind_worker_environment" for name, _ in self.orcas["mac"].calls))
        before = len(self.orcas["mac"].calls)
        self.orcas["mac"].terminal_replies[:] = [(0, ""), (0, "progress at recovery")]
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
                "FLEET_PROJECT": str(Path(self.worktree).resolve()), "FLEET_DB": "", "FLEET_API_URL": self.tracking.url,
                "FLEET_DISPATCH_ID": "ctx_recovered",
            },
        }])
        names = [name for name, _ in self.orcas["mac"].calls[before:]]
        self.assertLess(names.index("terminal_output"), names.index("bind_worker_environment"))
        self.assertLess(names.index("bind_worker_environment"), names.index("send_text"))
        shown = next(fields["argv"] for name, fields in self.orcas["mac"].calls[before:] if name == "terminal_output")
        self.assertIn("progress at recovery", str(self.orcas["mac"].calls[before + names.index("send_text")]))
        self.assertEqual(shown[:4], ["fleet", "lease", "show", "term_recovered"])

    def test_a_lost_local_acceptance_stores_the_binding_before_the_brief(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_local", "term_local")

        bound = self.brief_after_binding()
        self.lose(plant)
        self.pr = None
        self.check()
        self.assertEqual(len(self.starts()), started)
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.session.terminal), ("ctx_local", "term_local"))
        [(environment, text)] = bound
        self.assertEqual(environment["values"], {
            "FLEET_REPO": self.project.repository, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder",
            "FLEET_PROJECT": str(self.project.database.parent.parent),
            "FLEET_DB": str(self.project.database), "FLEET_DISPATCH_ID": "ctx_local",
        })
        self.assertIn("Merge base ", text)
        self.assertNotIn("FLEET_RUN", environment["values"])

    def test_a_recovered_lease_stores_the_receipt_account_when_it_is_the_allowed_orca_account(self):
        accounts = self.loop.machine["accounts"]
        self.loop.machine = {**self.loop.machine, "accounts": {
            **accounts, **{name: {**row, "orca_id": "orca-used"}
                           for name, row in accounts.items()
                           if isinstance(row, dict) and row.get("agent") == "codex" and "mac" in row.get("hosts", ())},
        }}
        self.queue_conflict()

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_receipt", "term_receipt", account="orca-used")

        seen = self.lose(plant)
        reserved = saved_intent(self.accounts, seen["request"])["account"]
        self.pr = None
        self.check()
        [lease] = self.leases()
        self.assertNotEqual(reserved, "orca-used")
        self.assertEqual((lease.session.account, lease.session.dispatch, lease.session.terminal),
                         (reserved, "ctx_receipt", "term_receipt"))

    def store_worker_receipt(self, request, dispatch, terminal, *, account="acct-mac", host=None, **outcome):
        self.orcas["mac"].request_receipts[(host, request)] = {
            "state": "completed", "method": "orchestration.workerStart",
            "receipt": {"dispatchId": dispatch, "accountId": account, **outcome,
                        "effects": [{"kind": "terminal", "action": "created", "role": "agent", "id": terminal}]},
        }
        if (outcome.get("state") not in {"starting", "outcome_unknown", "failed"}
                and outcome.get("turnStart") != "unobserved"):
            self.orcas["mac"].workers.append({"dispatchId": dispatch, "terminal": terminal, "state": "ready"})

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

    def test_a_stopped_original_stays_unleased_when_the_discovery_retry_is_not_accepted(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            original = retry_id(request)
            self.store_worker_receipt(original, "ctx_stopped", "term_stopped",
                                      state="outcome_unknown", turnStart="unobserved")
            self.store_worker_receipt(discovery_retry(original), "ctx_retry", "term_retry", state="starting")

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

    def test_an_unobserved_receipt_account_stays_reserved(self):
        self.queue_conflict()
        started = len(self.starts())

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_unseen", "term_unseen", account=None)

        self.lose(plant)
        self.pr = None
        self.check()
        self.check()
        self.assertEqual((len(self.starts()), self.leases(), self.ticket().state, self.ticket().ci_rounds),
                         (started, [], "ci_failed", 2))
        self.assertIsNotNone(saved_intent(self.accounts, rounds.request_key(self.ticket())))
        self.assertIsNone(self.accounts.read_worker_environment("term_unseen"))
        self.assertFalse(any(name in {"stop_worker", "send_text"} for name, _ in self.orcas["mac"].calls))

    def test_a_terminal_that_already_holds_this_dispatch_is_leased_without_another_brief(self):
        self.queue_conflict()

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_held", "term_held")

        self.lose(plant)
        values = {"FLEET_REPO": self.project.repository, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder",
                  "FLEET_PROJECT": str(self.project.database.parent.parent), "FLEET_DB": str(self.project.database),
                  "FLEET_DISPATCH_ID": "ctx_held"}
        write_environment(self.accounts, "term_held", values)
        planted = self.accounts.read_worker_environment("term_held")
        self.pr = None
        with patch("fleet.loop.run.custody.publish_environment") as publish:
            self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.session.terminal), ("ctx_held", "term_held"))
        self.assertEqual(lease.session.account, saved_intent(self.accounts, rounds.request_key(self.ticket()))["account"])
        self.assertFalse(publish.called)
        self.assertFalse(any(name == "send_text" for name, _ in self.orcas["mac"].calls))
        self.assertEqual(self.accounts.read_worker_environment("term_held"), planted)

    def test_a_paired_terminal_that_already_holds_this_dispatch_is_not_briefed_again(self):
        self.queue_conflict()

        def plant(request, _operation):
            self.orcas["mac"].environment = "paired"
            self.store_worker_receipt(retry_id(request), "ctx_paired", "term_paired", host="paired")

        self.loop.local_host = "other"
        self.loop.machine = {**self.loop.machine, "accounts": {**self.loop.machine["accounts"], "local_host": "other"}}
        self.orcas["mac"].terminal_replies.append((0, "progress at launch"))
        self.lose(plant)
        self.orcas["mac"].terminal_replies[:] = [(0, '{"values":{"FLEET_DISPATCH_ID":"ctx_paired"}}')] * 4
        self.pr = None
        self.check()
        self.assertEqual((self.leases()[0].session.dispatch, self.leases()[0].session.terminal),
                         ("ctx_paired", "term_paired"))
        self.assertFalse(any(name in {"send_text", "bind_worker_environment"} for name, _ in self.orcas["mac"].calls))

    def test_a_failed_brief_is_sent_on_the_next_pass_without_leaving_a_lease(self):
        self.queue_conflict()
        orca = self.orcas["mac"]

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_retry", "term_retry")

        bound = self.brief_after_binding()
        self.lose(plant)
        self.pr = None
        orca.fail_next("send_text")
        self.check()
        self.assertEqual((self.leases(), self.ticket().state), ([], "ci_failed"))
        self.assertEqual(self.accounts.read_worker_environment("term_retry")["values"]["FLEET_DISPATCH_ID"], "ctx_retry")
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.session.terminal), ("ctx_retry", "term_retry"))
        self.assertEqual([text for _environment, text in bound], [bound[0][1], bound[0][1]])
        self.assertIn("Merge base ", bound[0][1])
