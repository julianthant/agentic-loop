from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.run.gates import gate_pending

from .test_landing import LandingCase
from .test_rounds import BRANCH, run


class LandingGateTest(LandingCase):
    def gated_round(self):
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
            for _ in range(4):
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
        self.assertEqual((ticket.state, ticket.head_sha, ticket.notes), ("landing", head, "Gate round handed back."))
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
        self.clock.now += 61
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
