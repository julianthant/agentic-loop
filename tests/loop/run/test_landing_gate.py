from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.run import parking
from fleet.loop.run.gates import gate_pending, handed_back_at, queued_gate
from fleet.orca import OrcaError
from fleet.store import open_project
from fleet.store.landing import GATE_DONE, GATE_ROUND

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import BRANCH, run


class LandingGateTest(LandingCase):
    def gated_round(self, *, passes=4):
        row = self.tracking.rows[0]
        row["body"] += "\nGate: `copy proof`\n"
        row["comments"] = []
        self.approve()
        head = self.remote_sha()
        self.assertNotEqual(head, self.reviewed)
        self.assertEqual(self.ticket().state, "landing")
        self.runs(run(head, conclusion="success", number=102))
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(passes):
                self.check()
        return row, head

    def test_gated_ticket_merges_development_first_and_starts_one_gate_round_on_the_merged_head(self):
        row, head = self.gated_round()
        self.assertEqual(self.remote_sha(), head)
        self.assertEqual(self.ticket().state, "coding")
        [coder] = self.coders()
        self.assertIn(f"Gate round: run the copy proof gate once on head {head}", coder["brief"])
        self.assertIn(f"fleet done --pushed {head}", coder["brief"])
        self.assertEqual(self.ticket().ci_rounds, 0)
        self.assertTrue(self.pr["isDraft"])

    def test_development_is_not_merged_while_the_gate_round_runs(self):
        _, head = self.gated_round()
        self.command("switch", "main")
        self.commit_file("later.txt", "later development\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        for _ in range(3):
            self.check()
        self.assertEqual(self.remote_sha(), head)
        self.assertEqual(len(self.coders()), 1)

    def test_gate_round_hands_back_on_the_unchanged_head_and_is_not_repeated(self):
        row, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha), ("landing", head))
        self.assertTrue(ticket.notes.startswith(GATE_DONE))
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(4):
                self.check()
            self.assertEqual((self.ticket().state, len(self.coders())), ("landing", 1))
            self.assertIn(f"gate pending: copy proof (head {head[:10]})",
                          [item["reason"] for item in self.check()["decisions"]])

        row["comments"].append({"author_association": "OWNER",
                                "body": f"Ruling: copy proof gate **cleared** for {head} (acceptance at comment 123)."})
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
            self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])

    def test_cleared_gate_lands_the_proved_head_although_development_moved(self):
        row, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.command("switch", "main")
        self.commit_file("later.txt", "later development\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        row["comments"].append({"author_association": "OWNER",
                                "body": f"Ruling: copy proof gate **cleared** for {head}."})
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
            self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])
        self.assertEqual(self.remote_sha(), head)

    def test_gate_hold_ends_after_the_configured_timeout(self):
        row, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.command("switch", "main")
        self.commit_file("later.txt", "later development\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        self.loop.machine = self.loop.machine | {"gate_hold_minutes": 1}
        self.clock.now = handed_back_at(self.ticket()) + 61
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(3):
                self.check()
        self.assertNotEqual(self.remote_sha(), head)

    def test_only_a_trusted_ruling_naming_the_head_clears_the_gate(self):
        head = self.reviewed
        pending = f"gate pending: copy proof (head {head[:10]})"
        rejected = [
            {"author_association": "NONE", "body": f"Ruling: gate cleared for {head}."},
            {"author_association": "OWNER", "body": f"Ruling: copy proof gate **cleared** for {self.base}."},
            {"author_association": "OWNER", "body": f"Ruling: gate cleared for {head} is premature."},
            {"author_association": "OWNER", "body": f"Ruling: gate not cleared for {head}."},
        ]
        self.assertEqual(gate_pending("copy proof", rejected, head), pending)
        cleared = {"author_association": "OWNER",
                   "body": f"Ruling: copy proof gate **cleared** for {head} (acceptance at comment 123):\n\n- Copy proof passed."}
        self.assertIsNone(gate_pending("copy proof", [*rejected, cleared], head))

    def test_a_cleared_gate_carries_to_a_later_head_only_after_a_clearance(self):
        later = self.base
        carry = {"author_association": "OWNER",
                 "body": f"Ruling: the cleared copy-proof gate carries to landing head {later[:10]}."}
        cleared = {"author_association": "OWNER", "body": f"Ruling: copy proof gate **cleared** for {self.reviewed}."}
        self.assertEqual(gate_pending("copy proof", [carry], later), f"gate pending: copy proof (head {later[:10]})")
        self.assertIsNone(gate_pending("copy proof", [cleared, carry], later))

    def test_a_cancelled_gate_wake_returns_to_the_gate_round_and_keeps_its_head(self):
        _, head = self.gated_round()
        [lease] = self.leases()
        owner = {"issue": 1, **{field: getattr(lease.session, field)
                                for field in ("dispatch", "terminal", "host", "account", "route", "tier")}}
        with open_project(self.project.database) as store:
            with store._transaction(immediate=True):
                store.park_coder(owner, self.clock.now, 1)
            store.finish_parked_wake(store.parked_coder(1), cancelled=True)
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha, ticket.source), ("landing_retry", head, None))
        self.assertTrue(ticket.notes.startswith(GATE_ROUND))

    def test_a_dependency_block_keeps_the_gate_round_and_its_head(self):
        _, head = self.gated_round()
        [coder] = self.leases()
        code, output = self.invoke("--blocked", "Waiting on: issue:9", owner=(coder.session.dispatch, coder.session.terminal))
        self.assertEqual(code, 0, output)
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha, ticket.source), ("coding", head, "gate"))
        self.assertTrue(ticket.notes.startswith(GATE_ROUND))

    def test_the_gate_brief_asks_for_proof_without_a_new_push(self):
        _, head = self.gated_round()
        [coder] = self.coders()
        self.assertIn("/goal Prove the landing gate for", coder["brief"])
        self.assertIn("do not commit or push", coder["brief"])
        self.assertNotIn("hand off the pushed fix", coder["brief"])

    def test_the_hold_expires_from_the_handback_even_when_the_first_pass_comes_late(self):
        _, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.command("switch", "main")
        self.commit_file("later.txt", "later development\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        self.loop.machine = self.loop.machine | {"gate_hold_minutes": 0}
        self.clock.now = handed_back_at(self.ticket()) + 5
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(3):
                self.check()
        self.assertNotEqual(self.remote_sha(), head)

    def test_a_queued_gate_round_returns_to_landing_when_the_gate_is_cleared_before_dispatch(self):
        row, head = self.unleased_queue()
        row["comments"].append({"author_association": "OWNER", "body": f"Ruling: copy proof gate **cleared** for {head}."})
        starts = len(self.coders())
        for _ in range(3):
            self.check()
        self.assertEqual(len(self.coders()), starts)
        self.assertNotEqual(self.ticket().state, "landing_retry")

    def unleased_queue(self):
        row, head = self.gated_round()
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store.delete_lease(1, "coder")
            store._connection.execute("UPDATE tickets SET state = 'landing_retry', source = NULL WHERE issue = 1")
        self.assertEqual(self.ticket().state, "landing_retry")
        self.assertEqual(self.leases(), [])
        return row, head

    def test_a_queued_gate_round_returns_to_landing_when_the_exact_head_run_changes(self):
        _, head = self.unleased_queue()
        self.assertIn('"run": [102, 1]', self.ticket().failure)
        self.runs(run(head, conclusion="success", number=103))
        starts = len(self.coders())
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            self.check()
        self.assertEqual(len(self.coders()), starts)
        self.assertNotEqual(self.ticket().state, "landing_retry")

    def test_a_queued_gate_round_is_rebuilt_when_the_gate_changed_while_waiting(self):
        row, head = self.unleased_queue()
        row["body"] = row["body"].replace("copy proof", "storage proof")
        self.assertIn("run the copy proof gate once", self.ticket().notes)
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(3):
                self.check()
        self.assertNotIn("copy proof", self.ticket().notes or "")
        self.assertNotIn("copy proof", self.ticket().failure or "")
        self.assertIn(f"run the storage proof gate once on head {head}", self.ticket().notes)
        self.assertIn('"run": [102, 1]', self.ticket().failure)

    def test_a_waiting_gate_wake_delivers_the_renamed_brief_on_the_same_head(self):
        row, head, session, parked = self.waking_gate()
        row["body"] = row["body"].replace("copy proof", "storage proof")
        self.assertEqual(parking.deliver(self.loop, self.project, parked), "woke after 0 seconds parked")
        [brief] = [call["body"] for method, call in self.orcas[session.host].calls
                   if method == "send_mail" and call["request"] == "gate-wake"]
        self.assertIn(f"run the storage proof gate once on head {head}", brief)
        self.assertNotIn("copy proof", brief)
        self.assertEqual(self.ticket().head_sha, head)

    def waking_gate(self):
        row, head = self.gated_round()
        [lease] = self.leases()
        session = lease.session
        owner = {"issue": 1, **{field: getattr(session, field)
                                for field in ("dispatch", "terminal", "host", "account", "route", "tier")}}
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store.park_coder(owner, self.clock.now, 1)
            store.delete_lease(1, "coder")
            store._connection.execute("UPDATE tickets SET state = 'landing_retry', source = NULL WHERE issue = 1")
            queued = store.ticket_round(REPO, 1)
            self.assertTrue(store.begin_parked_wake(queued, store.parked_coder(1), "gate-wake", managed=False))
            parked = store.parked_coder(1)
        return row, head, session, parked

    def clear_gate(self, row, head):
        row["comments"].append({"author_association": "OWNER",
                                "body": f"Ruling: copy proof gate **cleared** for {head}."})

    def test_a_lost_gate_wake_reply_is_reconciled_when_the_gate_is_superseded(self):
        row, head, session, parked = self.waking_gate()
        orca = self.orcas[session.host]
        send_mail = orca.send_mail

        def lose_response(**fields):
            send_mail(**fields)
            raise OrcaError("mail response lost")

        with patch.object(orca, "send_mail", lose_response), self.assertRaisesRegex(OrcaError, "mail response lost"):
            parking.deliver(self.loop, self.project, parked)
        self.clear_gate(row, head)
        self.assertIn("woke", parking.deliver(self.loop, self.project, parked))
        self.assertNotIn(("close_terminal", {"terminal": session.terminal}), orca.calls)
        self.assertEqual([lease.session for lease in self.leases()], [session])
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("coding", head))
        with open_project(self.project.database) as store:
            self.assertIsNone(store.parked_coder(1))

    def test_an_undelivered_gate_wake_receipt_does_not_cancel_the_round(self):
        row, head, session, parked = self.waking_gate()
        orca = self.orcas[session.host]
        orca.sent[parked.wake_request] = None
        self.clear_gate(row, head)
        with self.assertRaisesRegex(OrcaError, "waiting for the wake delivery receipt"):
            parking.deliver(self.loop, self.project, parked)
        self.assertNotIn(("close_terminal", {"terminal": session.terminal}), orca.calls)
        self.assertEqual([lease.session for lease in self.leases()], [session])
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("coding", head))
        with open_project(self.project.database) as store:
            self.assertIsNotNone(store.parked_coder(1))

    def test_an_unissued_gate_wake_returns_to_landing_retry_on_the_same_head(self):
        row, head, session, parked = self.waking_gate()
        self.clear_gate(row, head)
        self.assertIn("cancelled", parking.deliver(self.loop, self.project, parked))
        self.assertIn(("close_terminal", {"terminal": session.terminal}), self.orcas[session.host].calls)
        self.assertEqual((self.ticket().state, self.ticket().head_sha, self.leases()), ("landing_retry", head, []))

    def gate_reasons(self):
        return [item["reason"] for item in self.check()["decisions"] if str(item["reason"]).startswith("gate pending")]

    def test_a_pending_gate_is_a_decision_only_after_proof_handback(self):
        row = self.tracking.rows[0]
        row["body"] += "\nGate: `copy proof`\n"
        row["comments"] = []
        self.approve()
        head = self.remote_sha()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(self.gate_reasons(), [])
        self.runs(run(head, status="queued", conclusion=None, number=102))
        self.assertEqual(self.gate_reasons(), [])
        self.runs(run(head, conclusion="success", number=102))
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(4):
                self.assertEqual(self.gate_reasons(), [])
        self.assertEqual(self.ticket().state, "coding")
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(4):
                self.check()
            self.assertIn(f"gate pending: copy proof (head {head[:10]})", self.gate_reasons())
        self.clear_gate(row, head)
        with patch("fleet.github.landing.gh", return_value=result):
            self.check()
            self.assertEqual(self.gate_reasons(), [])

    def cancel_gate_coder(self):
        [lease] = self.leases()
        session = lease.session
        owner = {"issue": 1, **{field: getattr(session, field)
                                for field in ("dispatch", "terminal", "host", "account", "route", "tier")}}
        with open_project(self.project.database) as store:
            with store._transaction(immediate=True):
                store.park_coder(owner, self.clock.now, 1)
            store.finish_parked_wake(store.parked_coder(1), cancelled=True)
        self.assertEqual(self.ticket().state, "landing_retry")

    def decision_reasons(self, result):
        return [item["reason"] for item in result["decisions"]]

    def exhaust_gate(self):
        parked = self.make_parkable()
        row, head = self.gated_round(passes=1)
        self.assertEqual((self.ticket().state, self.leases()), ("landing_retry", []))
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("UPDATE tickets SET ci_rounds = 3 WHERE issue = 1")
        self.assertEqual(self.ticket().ci_rounds, 3)
        started = len(self.coders())
        opened = self.check()
        self.assertEqual([(lease.session, lease.stage) for lease in self.leases()], [(parked, "Waking")])
        self.assertEqual(len(self.coders()), started)
        self.assertNotIn("stuck: 3 CI or landing rounds", self.decision_reasons(opened))
        with patch.object(self.orcas[parked.host], "send_mail",
                          side_effect=OrcaError("terminal gone", code="terminal_not_found")):
            self.check()
        self.assertEqual((self.ticket().state, self.leases()), ("landing_retry", []))
        for count in (1, 2):
            self.check()
            self.assertEqual(len(self.coders()), started + count)
            self.cancel_gate_coder()
        capped = self.check()
        self.assertEqual(len(self.coders()), started + 2)
        self.assertIn("stuck: 3 gate rounds", self.decision_reasons(capped))
        self.assertNotIn("stuck: 3 CI or landing rounds", self.decision_reasons(capped))
        self.assertEqual(self.ticket().state, "landing_retry")
        return row, head

    def test_a_gate_round_uses_its_own_attempt_limit(self):
        row, head = self.exhaust_gate()
        coders = len(self.coders())
        self.clear_gate(row, head)
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(len(self.coders()), coders)

    def test_an_exhausted_gate_stays_capped_while_the_same_proof_is_required(self):
        self.exhaust_gate()
        coders = len(self.coders())
        again = self.check()
        self.assertEqual(len(self.coders()), coders)
        self.assertEqual(self.ticket().state, "landing_retry")
        self.assertIn("stuck: 3 gate rounds", self.decision_reasons(again))
        self.assertNotIn("stuck: 3 CI or landing rounds", self.decision_reasons(again))

    def test_a_replacement_proof_can_start_after_the_previous_gate_is_exhausted(self):
        row, head = self.exhaust_gate()
        coders = len(self.coders())
        row["body"] = row["body"].replace("copy proof", "storage proof")
        self.check()
        self.assertEqual((self.ticket().state, self.leases()), ("landing_retry", []))
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("coding", head))
        self.assertEqual(len(self.coders()), coders + 1)
        self.assertIn(f"run the storage proof gate once on head {head}", self.coders()[-1]["brief"])
        self.assertEqual(queued_gate(self.ticket()), {"gate": "storage proof", "run": [102, 1], "attempts": 1})

    def test_an_exhausted_gate_returns_to_landing_when_the_gate_is_removed(self):
        row, _head = self.exhaust_gate()
        coders = len(self.coders())
        row["body"] = row["body"].replace("Gate: `copy proof`", "Gate: none")
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(len(self.coders()), coders)

    def test_an_exhausted_gate_returns_to_landing_when_a_later_run_supersedes_it(self):
        _row, head = self.exhaust_gate()
        coders = len(self.coders())
        self.runs(run(head, conclusion="success", number=103))
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(len(self.coders()), coders)
