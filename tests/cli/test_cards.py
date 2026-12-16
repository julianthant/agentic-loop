import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from fleet.loop.run.inputs import TrackingClient
from tests.github.fake import FakeLabels
from tests.loop.run.support import FakeTracking, MACHINE, REPO, row
from tests.loop.run.test_sample_retry import Script, envelope


class CardsTest(unittest.TestCase):
    def setUp(self):
        self.field = {"id": "STATUS", "options": [
            {"name": name, "id": f"id-{i}", "color": "BLUE", "description": f"option {i}"}
            for i, name in enumerate(("Todo", "Blocked", "Active", "Waiting", "Held", "Done"))]}
        self.renames = []

    def graphql(self, query, variables):
        if "updateProjectV2Field" in query:
            self.renames.append(variables["input"])
            self.field = {"id": "STATUS", "options": variables["input"]["singleSelectOptions"]}
            return {"updateProjectV2Field": {"projectV2Field": self.field}}
        self.assertEqual(variables, {"owner": REPO.split("/")[0], "board": 5})
        return {"owner": {"projectV2": {"field": self.field}}}

    def migrate(self, tracking, client=None):
        out, err = StringIO(), StringIO()
        with (patch("fleet.cli.ticket.tracking", return_value=[{"repository": REPO, "board": 5, "hosts": ["build-box"]}]),
              patch("fleet.cli.cards.GitHub.graphql", side_effect=self.graphql),
              patch("fleet.cli.cards.TrackingClient", return_value=tracking) if client is None else
              patch("fleet.cli.cards.TrackingClient", side_effect=client),
              patch("fleet.cli.cards.load_machine", return_value=MACHINE),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["cards", "migrate", "--project", REPO])
        return code, out.getvalue(), err.getvalue()

    def test_migrate_reports_only_changes_and_repeats_without_writes(self):
        rows = [row(i, "In Progress") for i in range(1, 7)]
        rows[0]["labels"] = [{"name": "later"}, {"name": "keep"}, {"name": "kind:ui"}]
        rows[1]["round"] = {"state": "coding", "blocked": "Waiting on: build-box offline"}
        rows[2]["leases"] = [{"role": "reviewer"}]
        rows[3]["round"] = {"state": "landing", "blocked": None}
        rows[3]["card"]["step"] = {"text": "Waiting on: operator"}
        rows[3]["labels"] = [{"name": "wait:operator"}]
        rows[4]["leases"] = [{"role": "coder", "harness": {"confirmed_exit": True}}]
        rows[5]["state"] = "closed"
        tracking = FakeTracking(rows)
        code, out, err = self.migrate(tracking)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(tracking.cards, [(1, "status", "Held"), (2, "status", "Waiting"),
                                          (3, "status", "Active"), (4, "status", "Active"), (5, "status", "Todo")])
        self.assertEqual({item["name"] for item in rows[0]["labels"]}, {"held", "keep", "tier:normal", "kind:backend"})
        self.assertNotIn({"name": "wait:operator"}, rows[3]["labels"])
        for text in ("#1", "Held", "+held", "-later", "wait:host", "Active", "Todo"):
            self.assertIn(text, out)
        self.assertNotIn("#6", out)
        tracking.cards.clear()
        with patch.object(tracking, "write_labels") as write:
            self.assertEqual(self.migrate(tracking), (0, "", ""))
            write.assert_not_called()
        self.assertEqual(tracking.cards, [])

    def test_missing_status_is_reported_and_does_not_prevent_other_tickets(self):
        tracking = FakeTracking([row(1) | {"labels": [{"name": "later"}]}, row(2, "Active")])
        tracking.status_options.remove("Held")
        code, out, err = self.migrate(tracking)
        self.assertEqual(code, 1)
        self.assertIn("option 'Held'", err)
        self.assertEqual(tracking.rows[0]["labels"], [{"name": "later"}])
        self.assertIn("#2", out)

    def test_migrate_renames_in_place_once_before_setting_active(self):
        expected = [option.copy() for option in self.field["options"]]
        self.field["options"][2]["name"] = "In Progress"
        tracking = FakeTracking([row(1) | {"round": {"state": "reviewing"}}])
        write = tracking.write_card

        def checked(repo, number, field, value):
            self.assertIn(value, [option["name"] for option in self.field["options"]])
            write(repo, number, field, value)

        tracking.write_card = checked
        code, out, err = self.migrate(tracking)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("In Progress", out)
        self.assertEqual(self.migrate(tracking), (0, "", ""))
        self.assertEqual(self.renames, [{"fieldId": "STATUS", "singleSelectOptions": expected}])
        self.assertEqual(tracking.cards, [(1, "status", "Active")])

    def test_incomplete_options_prevent_a_destructive_field_replacement(self):
        self.field["options"][2]["name"] = "In Progress"
        del self.field["options"][0]["id"]
        tracking = FakeTracking([row(1, "Waiting")])
        code, _, error = self.migrate(tracking)
        self.assertEqual(code, 1)
        self.assertIn("Status", error)
        self.assertEqual((self.renames, tracking.cards), ([], []))

    def test_a_rename_that_drops_option_ids_stops_before_card_writes(self):
        self.field["options"][2]["name"] = "In Progress"
        tracking = FakeTracking([row(1, "Waiting")])
        graphql = self.graphql

        def wrong_receipt(query, variables):
            result = graphql(query, variables)
            if "updateProjectV2Field" in result:
                return {"updateProjectV2Field": {"projectV2Field": {"id": "STATUS", "options": []}}}
            return result

        self.graphql = wrong_receipt
        code, _, error = self.migrate(tracking)
        self.assertEqual(code, 1)
        self.assertIn("option IDs", error)
        self.assertEqual(tracking.cards, [])

    def test_a_fresh_dead_harness_is_not_live_unless_its_round_is_in_flight(self):
        dead = [{"role": "coder", "harness": {"liveness": "dead", "observed_at": time.time() - 1}}]
        rows = [row(1, "Active") | {"leases": dead}, row(2, "Todo") | {"leases": dead, "round": {"state": "reviewing"}}]
        tracking = FakeTracking(rows)
        self.assertEqual(self.migrate(tracking)[0], 0)
        self.assertEqual(tracking.cards, [(1, "status", "Todo"), (2, "status", "Active")])

    def test_migrate_counts_only_a_working_review_of_the_current_head_as_active(self):
        now = time.time()
        working = {"turn": {"phase": "generating", "at": now, "tools": {}}}
        rows = []
        for number, (step, commit, harness) in enumerate((
                ("Waiting on: review", "a" * 40, working),
                ("Waiting on: review of the pushed head", "a" * 40, working),
                ("Waiting on: review", "b" * 40, working),
                ("Waiting on: review", "a" * 40, {"confirmed_exit": True}),
                ("Waiting on: operator", "a" * 40, working)), 1):
            ticket = row(number, "Waiting") | {"leases": [
                {"role": "coder"}, {"role": "reviewer", "stage": "Reviewing", "commit": commit, "harness": harness}]}
            ticket["card"]["step"] = {"text": step}
            rows.append(ticket)
        tracking = FakeTracking(rows)
        tracking.branch_heads = {"task/a": "a" * 40}
        code, _, err = self.migrate(tracking)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(tracking.cards, [(1, "status", "Active"), (2, "status", "Active")])
        self.assertEqual(self.migrate(tracking), (0, "", ""))
        tracking.cards.clear()
        rows[0]["leases"].pop()
        self.assertEqual(self.migrate(tracking)[0], 0)
        self.assertEqual(tracking.cards, [(1, "status", "Waiting")])

    def test_migrate_keeps_a_wait_the_reviewed_pull_request_cannot_answer(self):
        head, old = "a" * 40, "b" * 40
        harness = {"turn": {"phase": "generating", "at": time.time(), "tools": {}}}
        linked = {"number": 90, "state": "open", "head": {"sha": head}}
        unread = {"number": 90, "state": "OPEN", "repository": {"nameWithOwner": REPO}}
        foreign = unread | {"repository": {"nameWithOwner": "other/repo"}}
        cases = ((" of PR #90", linked, True), (" of PR #90", None, True), ("", None, True),
                 (" of PR #91 before #90 can merge", linked, False), (" of PR #91", None, False),
                 (f" of https://github.com/{REPO}/pull/91", linked, False), (" of pull request #92", linked, False),
                 ("", unread, False), ("", foreign, False), (" of PR other/repo#90", foreign, False))
        rows = []
        for number, (detail, pull, _) in enumerate(cases, 1):
            ticket = row(number, "Waiting") | {
                "labels": [{"name": "wait:evidence"}], "pull_request": pull,
                "leases": [{"role": "reviewer", "stage": "Reviewing", "commit": head, "harness": harness}]}
            ticket["card"]["step"] = {"text": f"Waiting on: review{detail}"}
            rows.append(ticket)
        tracking = FakeTracking(rows)
        tracking.branch_heads = {"task/a": head}
        tracking.pull_requests = {
            str(number): {"number": number, "state": state, "head": {"ref": branch, "sha": sha, "repo": {"full_name": REPO}}}
            for number, state, branch, sha in ((90, "open", "task/a", head), (91, "closed", "task/a", old),
                                               (92, "open", "task/b", head))}
        self.assertEqual(self.migrate(tracking)[::2], (0, ""))
        for (detail, pull, active), ticket in zip(cases, rows):
            with self.subTest(detail=detail, pull=pull):
                self.assertEqual(ticket["card"]["status"]["name"], "Active" if active else "Waiting")
                self.assertEqual({"name": "wait:evidence"} in ticket["labels"], not active)

    def test_a_second_process_reading_the_same_sample_reports_and_mutates_nothing(self):
        names = ("later", "tier:normal", "kind:backend", "wait:ci")
        ticket = row(1, "Held") | {"labels": [{"name": name} for name in names]}
        github = FakeLabels({1: set(names)})

        def client(*_):
            return TrackingClient("http://tracking.example", opener=Script([envelope([ticket]) | {"last_good_at": 1}]))

        with patch("fleet.loop.run.inputs.GitHub", side_effect=lambda: GitHub(github)):
            code, out, err = self.migrate(None, client)
            self.assertEqual((code, err, out), (0, "", "#1 +held -later -wait:ci\n"))
            self.assertEqual(len(github.mutations), 3)
            self.assertEqual(self.migrate(None, client), (0, "", ""))
        self.assertEqual(len(github.mutations), 3)
        self.assertEqual(github.labels[1], {"held", "tier:normal", "kind:backend"})
