import unittest

from fleet.loop.run.inputs import read_ticket

from .support import row

HEAD = "2b1c33c85e" + "0" * 30
PROPOSAL = {"issues": [1], "feature": "auth", "milestone": "M1", "batch_label": None, "branch": "task/a",
            "pr_title": "Ticket", "pr_body": "Closes #1", "commits": []}


def selected(pull, resume_head=HEAD):
    return row(body="Tier: normal\nKind: backend\nBranch: `task/a`") | {
        "pull_request": pull, "fleet_ticket": PROPOSAL | {"selected": True, "resume_head": resume_head}}


class ResumeCheckoutTest(unittest.TestCase):
    def test_a_resumed_ticket_checks_out_its_remote_branch_linked_to_its_draft_pull_request(self):
        _, info = read_ticket(selected({"number": 56, "head": {"ref": "task/a", "sha": HEAD}}))
        self.assertEqual(info.checkout("main"), {"base": "origin/task/a", "pr": 56})

    def test_a_fresh_ticket_starts_from_the_project_base_with_no_pull_request(self):
        _, info = read_ticket(row())
        self.assertEqual(info.checkout("main"), {"base": "main", "pr": None})

    def test_a_pull_request_without_a_selected_resume_head_is_not_linked(self):
        _, info = read_ticket(selected({"number": 56, "head": {"ref": "task/a", "sha": HEAD}}, resume_head=None))
        self.assertEqual(info.checkout("main"), {"base": "main", "pr": None})
