import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace

from fleet.loop.run.briefs import round_brief, worker_brief
from fleet.loop.run.followups import findings_request, follow_up, is_investigation
from fleet.loop.run.inputs import read_ticket

from .support import REPO, row

BODY = ("Outcome: the cause is known\nStop when: Post a diagnosis and hand it over with fleet ask. No empty push.\n"
        "Owned paths: none\nBranch: `task/a`\nTier: normal\nKind: backend\nGate: none\n")
GRANT = ("Ruling: approved follow-up for #1\nOutcome: the reader closes its file\n"
         "Owned paths: `src/reader.py`, tests/test_reader.py")
PUSH = "fleet done --pushed"


def ruling(body, at="2026-12-10T10:00:00Z", *, association="OWNER", edited=None, number=1):
    return {"id": number, "body": body, "author_association": association, "created_at": at,
            "updated_at": edited or at, "html_url": f"https://github.test/c/{number}"}


class FollowUpCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.project = SimpleNamespace(root=self.root, repository=REPO, base_branch="main")

    def info(self, *comments, body=BODY, **fields):
        return read_ticket(row(body=body) | {"comments": list(comments)} | fields)[1]

    def brief(self, *comments, restarted=False, body=BODY, answers=(), **fields):
        return worker_brief(self.project, self.info(*comments, body=body, **fields), restarted=restarted, answers=answers)

    def assert_read_only(self, brief, reason=""):
        self.assertIn("read-only investigation", brief)
        self.assertIn(reason, brief)
        self.assertIn("fleet ask --findings", brief)
        self.assertNotIn(PUSH, brief)
        self.assertNotIn("pr-body.md", brief)
        self.assertNotIn("hand off the pushed", brief)


class WorkerBriefTest(FollowUpCase):
    def test_a_grant_is_in_fresh_and_restarted_briefs_even_when_progress_is_newer(self):
        progress = self.root / "roadmap/tickets/1/progress.md"
        progress.parent.mkdir(parents=True)
        progress.write_text("Diagnosis done. Waiting for approval.", encoding="utf-8")
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                brief = self.brief(ruling(GRANT), restarted=restarted)
                self.assertEqual(brief.count(GRANT), 1)
                self.assertIn("https://github.test/c/1", brief)
                self.assertLess(brief.index("`Evidence: diagnosis`"), brief.index(PUSH))
                self.assertIn("Do not ask for a second approval", brief)
                self.assertNotIn("read-only investigation", brief)

    def test_an_investigation_without_a_grant_is_read_only(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                brief = self.brief(restarted=restarted)
                self.assert_read_only(brief, "no follow-up grant")
                self.assertEqual(brief.splitlines()[0],
                                 f"Investigate {REPO}#1 and send the findings to the orchestrator with fleet ask.")

    def test_an_answer_does_not_replace_a_grant(self):
        brief = self.brief(restarted=True, answers=("Go ahead and fix it.",))
        self.assert_read_only(brief)
        self.assertIn("An answer alone does not authorize edits", brief)

    def test_free_text_and_untrusted_grants_authorize_nothing(self):
        for comment in (ruling("Ruling: Approved for the requested sequence within #1. Use src/reader.py."),
                        ruling("Approved, go ahead with src/reader.py."),
                        ruling(GRANT, association="NONE"),
                        ruling(GRANT.removeprefix("Ruling: "))):
            with self.subTest(body=comment["body"]):
                self.assert_read_only(self.brief(comment), "no follow-up grant")

    def test_an_ambiguous_grant_is_read_only(self):
        for body in (GRANT.replace("#1", "#2"), GRANT.replace("#1", "other/app#1"), GRANT.replace("#1", "this ticket"),
                     GRANT.replace("Outcome: the reader closes its file\n", ""),
                     GRANT + "\nRuling: withdrawn. Do not edit.", GRANT + "\nOnly after Friday.",
                     GRANT + "\nOwned paths: src/other.py", GRANT + "\nOutcome: something else",
                     GRANT.split("Owned paths:")[0] + "Owned paths: none",
                     GRANT.split("Owned paths:")[0] + "Owned paths: the reader and its tests"):
            with self.subTest(body=body):
                self.assert_read_only(self.brief(ruling(body)))

    def test_a_changed_or_withdrawn_grant_is_read_only(self):
        self.assert_read_only(self.brief(ruling(GRANT, edited="2026-12-10T11:00:00Z")), "edited")
        for later in ("Ruling: withdraw the follow-up for #1.", "Ruling: leave src/reader.py alone.",
                      "Ruling: leave src/reader.py alone.\nResets: FIX count",
                      "Ruling: stop the fix.\nFollow-up: unchanged",
                      "Ruling: follow-up for #1 unchanged.\nStop the fix.",
                      "Ruling: follow-up for #2 unchanged."):
            with self.subTest(later=later):
                self.assert_read_only(
                    self.brief(ruling(GRANT), ruling(later, "2026-12-10T12:00:00Z", number=2)), "https://github.test/c/2")

    def test_an_older_ruling_edited_after_the_grant_restricts_it(self):
        older = ruling("Ruling: leave the reader alone.", "2026-12-10T09:00:00Z", edited="2026-12-10T12:00:00Z", number=2)
        self.assert_read_only(self.brief(older, ruling(GRANT)), "https://github.test/c/2")

    def test_unrelated_rulings_leave_the_grant_in_place(self):
        later = "2026-12-10T12:00:00Z"
        for other in (ruling("Ruling: measure first.", "2026-12-10T09:00:00Z", number=2),
                      ruling("Ruling: follow-up for #1 unchanged.\nResets: FIX count", later, number=2),
                      ruling(f"Ruling: operator approved {'a' * 40}.", later, number=2),
                      ruling("Ruling: stop the fix.", later, association="NONE", number=2),
                      ruling("The fix looks small.", later, number=2)):
            with self.subTest(body=other["body"]):
                self.assertIn(PUSH, self.brief(ruling(GRANT), other))

    def test_an_exact_continuation_restores_a_grant_after_another_ruling_but_never_an_invalid_one(self):
        other = ruling("Ruling: measure on a quiet host.", "2026-12-10T12:00:00Z", number=2)
        kept = ruling("Ruling: follow-up for #1 unchanged.", "2026-12-10T13:00:00Z", number=3)
        self.assertIn(PUSH, self.brief(ruling(GRANT), other, kept))
        self.assert_read_only(self.brief(ruling(GRANT, edited="2026-12-10T11:00:00Z"), kept), "edited")
        self.assert_read_only(self.brief(ruling(GRANT), other, kept | {"updated_at": "2026-12-10T14:00:00Z"}))
        self.assert_read_only(self.brief(kept), "no follow-up grant")

    def test_a_newer_grant_replaces_the_older_scope(self):
        newer = GRANT.replace("src/reader.py", "src/writer.py")
        brief = self.brief(ruling(GRANT), ruling(newer, "2026-12-10T12:00:00Z", number=2))
        self.assertIn("Change only src/writer.py, tests/test_reader.py.", brief)

    def test_protected_paths_and_gates_stay_outside_a_grant(self):
        for path in (".github/workflows/ci.yml", "fleet.toml", "**/ci.yml", ".", "*"):
            with self.subTest(path=path):
                self.assert_read_only(self.brief(ruling(GRANT + f", {path}")), "protected")
        self.assert_read_only(self.brief(ruling(GRANT), body=BODY.replace("Gate: none", "Gate: copy proof")), "Gate")

    def test_a_grant_is_spent_once_its_fix_merged(self):
        def merged(at, number=9, repository=REPO):
            return {"pull_request": {"number": number, "state": "closed", "merged_at": at},
                    "pull_requests": [{"number": number, "state": "MERGED", "repository": {"nameWithOwner": repository}}]}
        self.assert_read_only(self.brief(ruling(GRANT), **merged("2026-12-11T00:00:00Z")), "already used")
        resumed = (ruling("Ruling: stop the fix.", "2026-12-12T00:00:00Z", number=2),
                   ruling("Ruling: follow-up for #1 unchanged.", "2026-12-13T00:00:00Z", number=3))
        self.assert_read_only(self.brief(ruling(GRANT), *resumed, **merged("2026-12-11T00:00:00Z")), "already used")
        self.assertIn(PUSH, self.brief(ruling(GRANT), **merged("2026-12-09T00:00:00Z")))

    def test_implementation_tickets_keep_the_normal_route(self):
        for body in (BODY.replace("Owned paths: none", "Owned paths: src/"),
                     BODY.replace("Post a diagnosis and hand it over with fleet ask. No empty push.",
                                  "the final round hands it to the loop with `fleet done --pushed <sha>`."),
                     BODY.replace("Post a diagnosis and hand it over with fleet ask. No empty push.",
                                  "the reviewer clears it and it is merged."),
                     "Tier: normal\nKind: backend\nBranch: `task/a`"):
            with self.subTest(body=body):
                brief = self.brief(body=body)
                self.assertIn(PUSH, brief)
                self.assertNotIn("investigation", brief)

    def test_a_note_after_none_is_still_an_investigation(self):
        for value in ("none (read-only)", "none.", "None until a defect names them."):
            with self.subTest(value=value):
                self.assertTrue(is_investigation(BODY.replace("Owned paths: none", f"Owned paths: {value}")))

    def stop_when(self, text):
        return BODY.replace("Post a diagnosis and hand it over with fleet ask. No empty push.", text)

    def test_a_stop_line_that_only_mentions_a_push_is_an_investigation(self):
        for text in ("Report why the pushed head failed CI.", "Explain why fleet done --pushed refuses the head.",
                     "Find out which commit is merged.", "The report names the merged head.",
                     "Post the findings. Do not run fleet done --pushed.", "Post the findings. #15 is merged separately.",
                     "Document the failure of `fleet done --pushed` and send the diagnosis.",
                     "Run `fleet done --pushed` and record the refusal.", "Document that the fix is merged.",
                     "The report says the fix is merged.", "Post the diagnosis, then hand it to Fleet.",
                     "Hand the fix to Fleet with fleet ask --findings.", "Hand the pushed head's logs to Fleet for review.",
                     "Explain how the loop rebases, then the head is merged.", "Post the cause. The fix is merged in #15.",
                     "Post the diagnosis. Do not push the fix.", "When the fix is merged, report the outcome."):
            with self.subTest(text=text):
                self.assert_read_only(self.brief(body=self.stop_when(text)))

    def test_an_explicit_handback_is_an_implementation(self):
        for text in ("Hand the pushed head to Fleet with `fleet done --pushed <sha>` for CI, review and landing.",
                     "The completed scope is pushed and handed back with `fleet done --pushed <sha>`.",
                     "Hand the completed fix to Fleet with fleet done --pushed after copy proof.",
                     "Post the diagnosis, then hand the fix over with fleet done --pushed.",
                     "the final coder round pushes the completed scope and hands it to the loop with `fleet done --pushed <sha>`.",
                     "Push the completed task branch after any required operator approvals and hand it to Fleet for CI.",
                     "Hand the completed change to Fleet for task CI and landing.", "the pushed head is handed back.",
                     "the reviewer clears it and it is merged.", "the last batch is merged."):
            with self.subTest(text=text):
                brief = self.brief(body=self.stop_when(text))
                self.assertIn(PUSH, brief)
                self.assertNotIn("read-only investigation", brief)

    def test_a_returned_round_without_a_current_grant_gives_no_push_instruction(self):
        state = SimpleNamespace(worktree=str(self.root), source="review", state="fix", head_sha="1" * 40,
                                failure=None, notes="Change src/reader.py again and push.")
        withdrawn = self.info(ruling(GRANT), ruling("Ruling: stop.", "2026-12-10T12:00:00Z", number=2))
        self.assert_read_only(round_brief(None, self.project, withdrawn, state, remote=False))
        self.assertNotIn(state.notes, round_brief(None, self.project, withdrawn, state, remote=False))


class FindingsRequestTest(unittest.TestCase):
    def test_findings_have_one_request_until_the_next_trusted_ruling(self):
        first = ruling("Ruling: run probe A.", number=5)
        asked = findings_request(REPO, 1, [first])
        self.assertEqual(asked, findings_request(REPO.upper(), 1, [
            first, ruling("Evidence: diagnosis", "2026-12-11T10:00:00Z", number=6),
            ruling("Ruling: no", "2026-12-11T10:00:00Z", association="NONE", number=7)]))
        self.assertNotEqual(asked, findings_request(REPO, 1, []))
        self.assertNotEqual(asked, findings_request(REPO, 2, [first]))
        self.assertNotEqual(asked, findings_request(REPO, 1, [first, ruling("Ruling: run B.", "2026-12-11T10:00:00Z", number=8)]))


class PlainDataTest(unittest.TestCase):
    def test_a_configured_approval_path_is_protected(self):
        self.assertIsNone(follow_up(REPO, 1, BODY, [ruling(GRANT)]).reason)
        self.assertIn("protected", follow_up(REPO, 1, BODY, [ruling(GRANT)], protected=("src/reader.py",)).reason)
