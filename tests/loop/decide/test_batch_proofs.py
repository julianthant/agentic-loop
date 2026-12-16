import unittest

from fleet.loop.decide.batch_proofs import next_proof, select_proofs
from fleet.loop.decide.batch_run import proofs_pass

REPO = "owner/app"
HEAD = "a" * 40
BRANCH = "landing/batch/1-abc"
EXTRAS = {"package.yml": ["packages/**"], "docs.yml": ["docs/**"]}


def batch(**checks):
    return {"repository": REPO, "built_head": HEAD, "branch": BRANCH, "workflow": "batch.yml",
            "pull": {"number": 40, "node": "PR_40"}, "checks": checks,
            "run": {"id": 201, "number": 201, "attempt": 1, "workflow": "batch.yml", "event": "pull_request",
                    "head": HEAD, "status": "completed", "conclusion": "success"}}


KEY = "k" * 32


def manual(number, workflow="package.yml", attempt=1, conclusion="success", **fields):
    return {"id": number, "run_number": number, "run_attempt": attempt, "head_sha": HEAD, "head_branch": BRANCH,
            "display_title": f"Package proof {KEY}",
            "event": "workflow_dispatch", "path": f".github/workflows/{workflow}", "status": "completed",
            "conclusion": conclusion, "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO}} | fields


def pin(number=None, attempt=None):
    return {"ref": BRANCH, "key": KEY, "id": number, "attempt": attempt}


class SelectProofsTest(unittest.TestCase):
    def test_selects_only_workflows_whose_paths_changed_in_config_order(self):
        matches = {"package.yml": ["packages/a.py"], "docs.yml": []}
        self.assertEqual(select_proofs(EXTRAS, ["packages/a.py"], matches), ["package.yml"])
        self.assertEqual(select_proofs(EXTRAS, ["other.txt"], {"package.yml": [], "docs.yml": []}), [])
        self.assertEqual(select_proofs({}, [], {}), [])

    def test_incomplete_selection_data_fails_closed(self):
        for changed, matches in (([], {"package.yml": [], "docs.yml": []}), (["x"], {"package.yml": []}),
                                 (["x"], {"package.yml": [], "docs.yml": None}), (None, {}),
                                 (["x"], {"package.yml": [], "docs.yml": [], "other.yml": ["x"]})):
            with self.subTest(changed=changed, matches=matches):
                self.assertIsNone(select_proofs(EXTRAS, changed, matches))


class NextProofTest(unittest.TestCase):
    def test_no_selection_passes_without_dispatch(self):
        self.assertEqual(next_proof(batch(), "main", [], []), ("passed",))

    def test_undispatched_proof_is_dispatched_once_and_foreign_runs_fail_closed(self):
        self.assertEqual(next_proof(batch(), "main", ["package.yml"], []), ("dispatch", "package.yml"))
        kind, reason = next_proof(batch(), "main", ["package.yml"], [manual(300)])
        self.assertEqual(kind, "blocked")
        self.assertIn("did not dispatch", reason)

    def test_uncertain_dispatch_reconciles_by_correlation_and_never_repeats(self):
        sent = batch(**{"package.yml": pin()})
        self.assertEqual(next_proof(sent, "main", ["package.yml"], [manual(300)]),
                         ("pin", "package.yml", pin(300, 1)))
        for runs in ([], [manual(300, head_sha="b" * 40)], [manual(300, head_branch="landing/batch/2-def")],
                     [manual(300, event="pull_request")], [manual(300, workflow="docs.yml")]):
            with self.subTest(runs=runs):
                kind, reason = next_proof(sent, "main", ["package.yml"], runs)
                self.assertEqual(kind, "blocked")
                self.assertIn("not confirmed", reason)
        kind, reason = next_proof(sent, "main", ["package.yml"], [manual(300), manual(301)])
        self.assertEqual(kind, "blocked")
        self.assertIn("More than one", reason)

    def test_a_run_without_the_saved_key_is_never_adopted(self):
        for title in ("Package", f"Package proof {'x' * 32}", None):
            with self.subTest(title=title):
                for state in (batch(**{"package.yml": pin()}), batch(**{"package.yml": pin(300)})):
                    kind, reason = next_proof(state, "main", ["package.yml"], [manual(300, display_title=title)])
                    self.assertEqual(kind, "blocked")
                    self.assertIn("cannot be tied", reason)
        keyless = batch(**{"package.yml": pin() | {"key": None}})
        self.assertEqual(next_proof(keyless, "main", ["package.yml"], [manual(300)])[0], "blocked")

    def test_pinned_proof_needs_the_exact_run_head_and_latest_attempt(self):
        replied = batch(**{"package.yml": pin(300)})
        self.assertEqual(next_proof(replied, "main", ["package.yml"], [manual(300)]),
                         ("pin", "package.yml", pin(300, 1)))
        pinned = batch(**{"package.yml": pin(300, 1)})
        self.assertEqual(next_proof(pinned, "main", ["package.yml"], [manual(300)]), ("passed",))
        self.assertEqual(next_proof(pinned, "main", ["package.yml"], [manual(300, status="in_progress", conclusion=None)]),
                         ("waiting",))
        self.assertEqual(next_proof(pinned, "main", ["package.yml"], [manual(300, attempt=2, status="queued")]),
                         ("pin", "package.yml", pin(300, 2)))
        retried = batch(**{"package.yml": pin(300, 2)})
        for state, runs, text in ((pinned, [manual(300, conclusion="failure")], "ended with failure"),
                                  (pinned, [manual(300, conclusion="cancelled")], "ended with cancelled"),
                                  (pinned, [], "Tracking does not show"),
                                  (pinned, [manual(300, head_sha="b" * 40)], "Tracking does not show"),
                                  (retried, [manual(300, attempt=1)], "recorded package.yml attempt"),
                                  (retried, [manual(300, attempt=2), manual(301)], "More than one")):
            with self.subTest(runs=runs):
                kind, reason = next_proof(state, "main", ["package.yml"], runs)
                self.assertEqual(kind, "blocked")
                self.assertIn(text, reason)

    def test_dispatches_every_proof_while_another_is_running(self):
        running = batch(**{"package.yml": pin(300, 1)})
        runs = [manual(300, status="in_progress", conclusion=None)]
        self.assertEqual(next_proof(running, "main", ["package.yml", "docs.yml"], runs), ("dispatch", "docs.yml"))

    def test_changed_selection_or_correlation_holds(self):
        for state, chosen in ((batch(**{"docs.yml": pin(301, 1)}), ["package.yml"]),
                              (batch(**{"package.yml": pin(300, 1) | {"ref": "landing/batch/2-def"}}), ["package.yml"])):
            with self.subTest(state=state):
                self.assertEqual(next_proof(state, "main", chosen, [manual(300), manual(301, "docs.yml")])[0], "blocked")


class ProofsPassTest(unittest.TestCase):
    def setUp(self):
        self.pr_run = manual(201, "batch.yml", event="pull_request",
                             pull_requests=[{"number": 40, "base": {"ref": "main"}}])
        self.rows = [{"name": "checks", "bucket": "pass", "id": 201}]

    def passes(self, state, chosen, *runs, rows=None):
        found = {run["id"]: run for run in (self.pr_run, *runs)}
        return proofs_pass(state, "main", found, {"checks"}, self.rows if rows is None else rows, chosen)

    def test_merge_needs_exactly_the_selected_proofs_green_on_their_pinned_attempt(self):
        state = batch(**{"package.yml": pin(300, 1)})
        self.assertTrue(self.passes(state, ["package.yml"], manual(300)))
        self.assertTrue(self.passes(batch(), [], manual(300)))
        for chosen, runs in ((["package.yml", "docs.yml"], [manual(300)]), ([], [manual(300)]),
                             (["package.yml"], [manual(300, attempt=2)]), (["package.yml"], [manual(300, conclusion="failure")]),
                             (["package.yml"], [manual(300, head_sha="b" * 40)]), (["package.yml"], [])):
            with self.subTest(chosen=chosen, runs=runs):
                self.assertFalse(self.passes(state, chosen, *runs))
        self.assertFalse(self.passes(batch(**{"package.yml": pin(300)}), ["package.yml"], manual(300)))
        self.assertFalse(self.passes(batch(**{"package.yml": pin(300, 1) | {"key": None}}), ["package.yml"], manual(300)))

    def test_a_manual_proof_never_stands_in_for_a_required_pr_check(self):
        state = batch(**{"package.yml": pin(300, 1)})
        self.assertFalse(self.passes(state, ["package.yml"], manual(300), rows=[{"name": "checks", "bucket": "pass", "id": 300}]))
