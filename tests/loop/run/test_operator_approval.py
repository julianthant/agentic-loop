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
