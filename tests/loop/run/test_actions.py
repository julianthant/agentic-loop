import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.actions import Seat, claim_text, pr_mid_merge

from .support import REPO, ROUTE


class ActionContractTest(unittest.TestCase):
    def test_merge_guard_is_conservative_when_queue_state_cannot_be_read(self):
        cases = (
            ("queued", 0, '{"state":"OPEN","autoMergeRequest":{"enabledAt":"now"}}', True),
            ("not queued", 0, '{"state":"OPEN","autoMergeRequest":null}', False),
            ("failed", 1, '{"state":"OPEN","autoMergeRequest":null}', True),
            ("unreadable", 0, "<invalid JSON>", True),
        )
        for label, returncode, stdout, expected in cases:
            with (
                self.subTest(label=label),
                patch("fleet.loop.run.actions.gh", return_value=SimpleNamespace(returncode=returncode, stdout=stdout)),
            ):
                self.assertIs(pr_mid_merge(REPO, "task/example"), expected)
        with patch("fleet.loop.run.actions.gh", side_effect=GitHubError("unavailable")):
            self.assertTrue(pr_mid_merge(REPO, "task/example"))

    def test_public_claim_contains_a_short_tag_instead_of_the_account_name(self):
        account = "private-account-name"
        text = claim_text(Seat("mac", account, ROUTE, "normal", "0123456789ab"))
        self.assertRegex(text, r" [0-9a-f]{6}$")
        self.assertNotIn(account, text)
