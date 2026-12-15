import textwrap
import unittest
from contextlib import suppress
from unittest.mock import patch

from fleet.loop.run.harness import prompt_text
from fleet.store import DecisionsStore
from fleet.store.accounts import BLOCKED_AT_PROMPT

from .test_blocked_first_screen import StuckCase

NOTE = ("Note: You’re in a subdirectory of a Git project. Trusting will apply to the repository root:", "/work/app")
TRUST = "Trust this folder? Codex can read, edit, and run files here, subject to your permission settings."
MENU = ("› 1. Trust and continue", "  2. Back to Agent Command Center")
HINT = "  enter continue · esc back · ⌃c quit"
FOLDER = "/work/app/" + "/".join(("a-rather-long-directory-name",) * 5)


def trust_screen(width, *, note):
    rows = []
    for text in ("Folder access", FOLDER, *(NOTE if note else ()), TRUST):
        rows += [f"  {line}" for line in textwrap.wrap(text, width - 4)] + [""]
    return (*rows, *MENU, "", HINT)


class FolderTrustMatcherTest(unittest.TestCase):
    def test_the_screen_is_recognised_at_each_width_with_and_without_the_subdirectory_note(self):
        for width in (80, 130):
            for note in (True, False):
                with self.subTest(width=width, note=note):
                    matched = prompt_text("codex", ["OpenAI Codex", "", *trust_screen(width, note=note), "", ""])

                    self.assertIsNotNone(matched)
                    self.assertEqual(matched.splitlines()[0], "Folder access")
                    self.assertEqual(matched.splitlines()[-1], "2. Back to Agent Command Center")
                    self.assertEqual("Git project" in matched, note)

    def test_a_working_session_that_quotes_the_screen_is_not_matched(self):
        screen = trust_screen(130, note=True)
        quotes = {
            "above the composer": (*screen, "", "› Write tests for this change", "", "  gpt-sol medium · /work/app"),
            "above a running turn": (*screen, "• Working (12s • esc to interrupt)"),
            "in prose": ("• The screen shows `Folder access`, then", f"  `{TRUST}`", "  and `1. Trust and continue`,",
                         "  `2. Back to Agent Command Center` and", f"  `{HINT.strip()}`."),
            "menu without the question": ("Folder access is described in the brief.", *MENU, HINT),
            "as a quoted block": tuple(f"> {line}" for line in screen),
        }
        for name, tail in quotes.items():
            with self.subTest(name):
                self.assertIsNone(prompt_text("codex", tail))

    def test_the_codex_screen_is_not_a_claude_prompt(self):
        self.assertIsNone(prompt_text("claude", trust_screen(130, note=True)))


class NoFirstTurnTest(StuckCase):
    def decisions(self):
        return DecisionsStore(self.accounts.path).list_decisions()

    def wait(self, seconds):
        self.clock.now += seconds
        self.seen()
        return self.check()

    def test_the_folder_trust_screen_holds_the_account_and_moves_the_ticket(self):
        self.stuck(screen=trust_screen(80, note=True))
        self.free_claude()

        self.wait(11 * 60)

        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.session.route), ("acct-claude", "claude/opus/medium"))
        [account] = [row for row in self.accounts.list_accounts(now=self.clock.now) if row.key.account == "acct-mac"]
        self.assertEqual(account.reason, BLOCKED_AT_PROMPT)
        [decision] = self.blocked()
        self.assertIn("Folder access", decision.body)
        self.assertEqual([name for name, _ in self.orcas["mac"].calls if name in ("send_text", "interrupt")], [])

    def test_an_unrecognised_screen_raises_one_decision_with_the_account_and_its_last_lines(self):
        self.stuck(screen=("Scrolled away", *(f"line {number}" for number in range(1, 15)),
                           "Brand new question?", "", "", ""))

        self.wait(599)
        self.assertEqual(self.decisions(), [])
        self.wait(1)

        [decision] = self.decisions()
        self.assertEqual(decision.kind, "no first turn")
        self.assertIn("#1 ", decision.subject)
        self.assertIn("acct-mac", decision.subject)
        self.assertIn("acct-mac", decision.body)
        self.assertIn("line 1\n", decision.body)
        self.assertIn("line 14\nBrand new question?", decision.body)
        self.assertNotIn("Scrolled away", decision.body)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

        self.wait(60)
        self.assertEqual(len(self.decisions()), 1)
        DecisionsStore(self.accounts.path).resolve(decision.message_id)
        self.wait(60)
        self.assertEqual(self.decisions(), [])

    def test_a_blank_screen_still_raises_the_decision(self):
        self.stuck(screen=())

        self.wait(600)

        [decision] = self.decisions()
        self.assertIn("blank", decision.body)

    def test_a_trust_screen_after_a_blank_one_replaces_the_fallback_with_the_hold(self):
        self.stuck(screen=())
        self.free_claude()
        self.wait(600)
        [fallback] = self.decisions()
        self.assertEqual(fallback.kind, "no first turn")
        self.orcas["mac"].screens["term_old_1"] = list(trust_screen(80, note=False))

        with patch.object(DecisionsStore, "add", side_effect=RuntimeError("interrupted")), suppress(RuntimeError):
            self.wait(60)
        self.assertEqual([decision.kind for decision in self.decisions()], ["no first turn"])
        self.wait(60)
        self.wait(60)

        [decision] = self.decisions()
        self.assertEqual((decision.message_id, decision.kind), (fallback.message_id, "blocked"))
        self.assertIn("Folder access", decision.body)
        self.assertIn("held", decision.body)
        [account] = [row for row in self.accounts.list_accounts(now=self.clock.now) if row.key.account == "acct-mac"]
        self.assertEqual(account.reason, BLOCKED_AT_PROMPT)
        [lease] = self.leases()
        self.assertEqual(lease.session.account, "acct-claude")
