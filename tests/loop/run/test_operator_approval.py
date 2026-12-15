from types import SimpleNamespace
from unittest.mock import patch

from .test_landing import LandingCase
from .test_rounds import run


class OperatorApprovalTest(LandingCase):
    def green_landing(self, path="task.txt"):
        self.allow_resolution()
        config = self.project.root / "fleet.toml"
        config.write_text(f'operator_approval_paths = ["{path}"]\n' + config.read_text())
        self.approve()
        head = self.remote_sha()
        self.runs(run(head, conclusion="success", number=102))
        self.comments = self.tracking.rows[0]["comments"] = []
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        self.gh = self.enterContext(patch("fleet.github.landing.gh", return_value=result))
        return head

    def assert_lands(self, head):
        self.check()
        self.assertEqual(self.gh.call_args.args[0][-2:], ["--match-head-commit", head])
        self.assertIsNone(self.ticket().blocked)

    def test_waits_for_trusted_approval_of_the_landing_head(self):
        head = self.green_landing()
        self.comments.extend([
            {"author_association": "NONE", "body": f"Ruling: operator approved {head}."},
            {"author_association": "OWNER", "body": f"Ruling: operator has not approved {head}."},
            {"author_association": "OWNER", "body": f"Ruling: operator approved {head} if checks pass."},
        ])
        self.check()
        for _ in range(2):
            [decision] = self.check()["decisions"]
            self.assertEqual(decision["reason"], "waiting: operator approval")
            self.assertEqual(self.ticket().blocked, decision["reason"])
        self.assertTrue(self.pr["isDraft"])
        self.assertTrue(all(call.args[0][1] == "checks" for call in self.gh.call_args_list))
        self.comments.append({"author_association": "OWNER", "body": f"Ruling: operator approved {head}."})
        self.assert_lands(head)

    def test_base_only_changes_do_not_require_approval(self):
        self.assert_lands(self.green_landing("shared.txt"))

    def test_approval_carries_across_base_merge_and_unrelated_task_edits(self):
        (self.worktree / "ci").mkdir()
        approved = self.commit_file("ci/check", "run checks\n")
        self.reviewed = self.commit_file("task.txt", "later edit\n")
        self.command("push", "origin", "HEAD")
        head = self.green_landing("ci/")
        self.assertNotEqual(head, self.reviewed)
        self.comments.append({"author_association": "MEMBER",
                              "body": f"Ruling: workflow diff approved at `{approved[:10]}`."})
        self.assert_lands(head)

    def test_one_extra_space_invalidates_the_previous_approval(self):
        approved = self.reviewed
        self.reviewed = self.commit_file("task.txt", "reviewed task \n")
        self.command("push", "origin", "HEAD")
        self.green_landing()
        self.comments.append({"author_association": "OWNER", "body": f"Ruling: operator approved {approved}."})
        self.check()
        self.assertEqual(self.ticket().blocked, "waiting: operator approval")
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual([call.args[0][1] for call in self.gh.call_args_list], ["checks"])
