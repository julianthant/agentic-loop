from unittest import TestCase

from fleet.github.client import GitHub, GitHubError
from tests.github.fake import FakeGh


class GitHubClientTest(TestCase):
    def test_comment_posts_the_body_and_returns_its_url(self):
        gh = FakeGh()
        self.assertEqual(GitHub(gh).comment("team/project", 7, "Hello"), "https://example.test/comment")
        self.assertEqual(gh.calls, [("POST repos/team/project/issues/7/comments", {"body": "Hello"})])

    def test_card_field_resolves_the_option_and_skips_a_value_already_set(self):
        gh = FakeGh()
        github = GitHub(gh)
        github.set_card_field("CARD", "status", "Todo")
        github.set_card_field("CARD", "status", "Todo")
        self.assertEqual(gh.names(), ["CardField", "SetCardField", "CardField"])
        self.assertEqual(gh.calls[1][1]["input"], {"projectId": "BOARD", "itemId": "CARD", "fieldId": "STATUS",
                                                   "value": {"singleSelectOptionId": "todo"}})

    def test_failed_calls_raise_with_github_message(self):
        with self.assertRaisesRegex(GitHubError, "Validation Failed"):
            GitHub(FakeGh(fail={"issue"})).rest("POST", "repos/team/project/issues", {})
        with self.assertRaisesRegex(GitHubError, "AddCard refused"):
            GitHub(FakeGh(fail={"AddCard"})).graphql("mutation AddCard { x }", {})
