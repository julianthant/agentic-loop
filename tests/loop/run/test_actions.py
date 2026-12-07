import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run import actions
from fleet.loop.run.actions import Seat, claim_text, note_worker_refusal, pr_mid_merge, worker_request, worker_start_key
from fleet.orca import OrcaError
from fleet.store import LeaseSession, head_author
from fleet.store.accounts import AccountsStore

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


class StartingHeadTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.accounts = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.orca = SimpleNamespace()

    def base(self, head, request="fleet:team/project#7:coder:claim-1"):
        with patch("fleet.loop.run.actions.worktree_head", return_value=head):
            return actions.reserved_base(self.accounts, self.orca, "/worktree", request, fenced=True)

    def test_a_replayed_launch_keeps_the_head_it_sampled_before_the_first_attempt(self):
        first = self.base("b" * 40)
        self.accounts.record_check(worker_start_key(worker_request(self.accounts, "fleet:team/project#7:coder:claim-1")),
                                   {"run": "run", "checked_at": 1.0})

        self.assertEqual((first, self.base("h" * 40)), ("b" * 40, "b" * 40))

    def test_a_launch_reserved_before_its_starting_head_was_kept_has_none(self):
        request = "fleet:team/project#7:coder:old"
        self.accounts.record_check(worker_start_key(worker_request(self.accounts, request)),
                                   {"run": "run", "checked_at": 1.0})

        self.assertIsNone(self.base("h" * 40, request))

    def test_a_refused_launch_samples_again_for_its_retry(self):
        self.base("b" * 40)
        note_worker_refusal(self.accounts, "fleet:team/project#7:coder:claim-1")

        self.assertEqual(self.base("c" * 40), "c" * 40)

    def test_starting_heads_are_captured_once_and_only_behind_a_fence_on_every_path(self):
        incumbent = LeaseSession("ctx_old", "term_old", "mac", "acct", ROUTE, "normal")

        def stopper(error=None):
            def stop(*_args, **_kwargs):
                if error:
                    raise error
            return SimpleNamespace(stop_worker=stop)

        table = (
            ("start", True, "b" * 40),
            ("restart, incumbent stopped", actions.fence(stopper(), incumbent), "b" * 40),
            ("restart, incumbent already gone",
             actions.fence(stopper(OrcaError("gone", code="dispatch_not_found")), incumbent), "b" * 40),
            ("restart, stop unconfirmed", actions.fence(stopper(OrcaError("slow", code="runtime_timeout")), incumbent),
             None),
            ("restart, incumbent host down", actions.fence(None, incumbent), None),
            ("handoff by the departing session", True, "b" * 40),
            ("handoff run for another session", False, None),
            ("promote on the coder's host", True, "b" * 40),
            ("promote on another host", False, None),
        )
        incumbent_head, successor_head = "b" * 40, "s" * 40
        ancestry = {("0" * 40, incumbent_head): False, ("b" * 40, incumbent_head): True,
                    ("0" * 40, successor_head): False, ("b" * 40, successor_head): False}
        for path, fenced, expected in table:
            with self.subTest(path):
                request = f"fleet:team/project#7:coder:{path}"
                with patch("fleet.loop.run.actions.worktree_head", return_value=incumbent_head):
                    first = actions.reserved_base(self.accounts, self.orca, "/worktree", request, fenced=fenced)
                self.accounts.record_check(worker_start_key(worker_request(self.accounts, request)),
                                           {"run": "run", "checked_at": 1.0})
                with patch("fleet.loop.run.actions.worktree_head", return_value=successor_head):
                    replayed = actions.reserved_base(self.accounts, self.orca, "/worktree", request, fenced=True)
                sessions = [{"route": "codex/sol/medium", "base": "0" * 40},
                            {"route": "claude/opus/medium", "base": replayed}]

                def author(head):
                    return head_author(sessions, lambda base: ancestry.get((base, head)))

                self.assertEqual((first, replayed), (expected, expected))
                self.assertEqual(author(incumbent_head), "codex/sol/medium" if expected else None)
                self.assertEqual(author(successor_head), "claude/opus/medium" if expected else None)
        legacy = [{"route": "codex/sol/medium", "base": None}, {"route": "claude/opus/medium", "base": "b" * 40}]
        self.assertIsNone(head_author(legacy, lambda base: False))
