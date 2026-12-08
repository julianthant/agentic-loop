import sqlite3
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.actions import Seat, claim_text, pr_mid_merge
from fleet.loop.run.inputs import read_ticket
from fleet.store import LeaseSession, open_project

from .support import MACHINE, REPO, ROUTE, LoopCase

WITH_THE_LOOP = ("ci_pending", "ci_green", "reviewing", "push", "landing", "landing_check")
WITH_A_CODER = ("coding", "fix", "ci_failed", "landing_retry")


def seed_round(database, repository, issue, state):
    session = LeaseSession("ctx_done", "term_done", "mac", "acct-done", ROUTE, "normal")
    with open_project(database) as store:
        store.open_lease(issue, "coder", repository=repository, stage="Coding", session=session)
        store.complete_round(repository, issue, dispatch="ctx_done", terminal="term_done", branch="task/a",
                             worktree="/worktrees/a", blocked="stopped")
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE tickets SET state = ? WHERE issue = ?", (state, issue))


def start_events(database):
    with closing(sqlite3.connect(database)) as connection:
        return [text for text, in connection.execute(
            "SELECT text FROM events WHERE kind = 'started' AND dispatch != 'ctx_done'")]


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


class LoopStartAdmissionTest(LoopCase):
    def start(self, claim="aaa"):
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        actions.start(self.tracking, self.orcas["mac"], self.accounts, self.project, info,
                      Seat("mac", "acct-mac", ROUTE, "normal", claim), Action("start", 1, "coder", 0, "normal"),
                      run="run_fleet", machine=MACHINE | {"limits": {"acct-mac": {"sessions": len(WITH_A_CODER)}}})

    def test_a_round_with_the_loop_starts_no_coder_and_writes_no_card(self):
        for state in WITH_THE_LOOP:
            with self.subTest(state=state):
                seed_round(self.project.database, REPO, 1, state)
                with self.assertRaisesRegex(RuntimeError, f"round is {state}"):
                    self.start()
                self.assertEqual((self.orcas["mac"].workers, self.leases(), self.tracking.cards), ([], [], []))

    def test_a_round_waiting_for_a_coder_starts(self):
        for state in WITH_A_CODER:
            with self.subTest(state=state):
                seed_round(self.project.database, REPO, 1, state)
                self.start(claim=state)
                [lease] = self.leases()
                with open_project(self.project.database) as store:
                    store.delete_lease(1, "coder", session=lease.session)
