import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.run.gate_proof import PERSON_GATES, gate_reason

from .test_landing import LandingCase
from . import test_landing_gate

HEAD = "0123456789abcdef0123456789abcdef01234567"
TWIN = "fedcba9876543210fedcba9876543210fedcba98"
OTHER = "aaaaaaaaaabbbbbbbbbbccccccccccdddddddddd"


def comment(body, association="OWNER"):
    return {"body": body, "author_association": association}


def same_tree(token):
    return TWIN.startswith(token)


def reason(gate, *comments, people=PERSON_GATES):
    return gate_reason(gate, list(comments), HEAD, people, same_tree)


class GateReasonTest(unittest.TestCase):
    def test_person_gates_default_to_operator_preview_and_live_dry_run(self):
        self.assertEqual(PERSON_GATES, ("operator preview", "live dry run"))

    def test_trusted_evidence_naming_the_head_clears_a_gate_that_needs_no_person(self):
        self.assertIsNone(reason("copy proof", comment(f"Evidence: copy proof\n\nPassed on {HEAD}.")))
        self.assertIsNone(reason("copy proof", comment(f"## Evidence: copy-proof\nAt {HEAD[:10]}.")))
        self.assertIsNone(reason("copy proof", comment(f"Evidence: Copy Proof at {TWIN[:12]}")))

    def test_evidence_that_does_not_prove_this_head_leaves_the_gate_pending(self):
        pending = f"gate pending: copy proof (head {HEAD[:10]})"
        for body, association in (
                (f"Evidence: copy proof at {HEAD}", "NONE"),
                (f"Evidence: copy proof at {HEAD[:9]}", "OWNER"),
                (f"Evidence: copy proof at {OTHER}", "OWNER"),
                (f"Evidence: copy proofs at {HEAD}", "OWNER"),
                (f"Evidence: other gate at {HEAD}", "OWNER"),
                (f"Proof below.\nEvidence: copy proof at {HEAD}", "OWNER")):
            with self.subTest(body=body):
                self.assertEqual(reason("copy proof", comment(body, association)), pending)

    def test_a_person_gate_ignores_evidence_and_still_clears_on_a_ruling(self):
        evidence = comment(f"Evidence: operator preview at {HEAD}")
        self.assertEqual(reason("operator preview", evidence), f"gate pending: operator preview (head {HEAD[:10]})")
        self.assertEqual(reason("live-dry-run", comment(f"Evidence: live dry run at {HEAD}")),
                         f"gate pending: live-dry-run (head {HEAD[:10]})")
        ruling = comment(f"Ruling: operator preview gate cleared for {HEAD}.")
        self.assertIsNone(reason("operator preview", evidence, ruling))

    def test_the_project_names_its_own_person_gates(self):
        people = ("copy proof",)
        self.assertEqual(reason("copy proof", comment(f"Evidence: copy proof {HEAD}"), people=people),
                         f"gate pending: copy proof (head {HEAD[:10]})")
        self.assertIsNone(reason("operator preview", comment(f"Evidence: operator preview {HEAD}"), people=people))

    def test_no_gate_is_never_pending(self):
        self.assertIsNone(reason("", comment("nothing")))


class ProvenGateLandingTest(LandingCase):
    gated_round = test_landing_gate.LandingGateTest.gated_round

    def handed_back(self):
        row, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        return row, head

    def landing_calls(self):
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
            return [call.args[0][1] for call in gh.call_args_list]

    def person_gates(self, *names):
        listed = ", ".join(f'"{name}"' for name in names)
        (self.project.root / "fleet.toml").write_text(
            'repository = "example-org/example-app"\nboard = 1\nbase_branch = "main"\n'
            'task_ci_workflow = "ci.yml"\nrelease_workflow = "ci.yml"\nstaging_branch = "main"\n'
            f'production_branch = "main"\n[hosts.mac]\ncheckout = "."\n[tickets]\nperson_gates = [{listed}]\n',
            encoding="utf-8",
        )

    def test_posted_evidence_for_the_landing_head_lands_without_a_ruling(self):
        row, head = self.handed_back()
        self.assertNotIn("merge", self.landing_calls())
        row["comments"].append(comment(f"Evidence: copy proof\n\nThe copy matched on {head[:10]}."))
        self.assertEqual(self.landing_calls(), ["checks", "ready", "merge"])
        self.assertEqual(self.remote_sha(), head)

    def test_evidence_on_a_commit_with_the_same_tree_lands_the_head(self):
        row, head = self.handed_back()
        twin = self.command("commit-tree", f"{head}^{{tree}}", "-m", "same tree")
        self.assertNotEqual(twin, head)
        row["comments"].append(comment(f"Evidence: copy proof at {twin}"))
        self.assertEqual(self.landing_calls(), ["checks", "ready", "merge"])

    def test_a_gate_the_project_reserves_for_a_person_waits_for_a_ruling(self):
        self.person_gates("copy proof")
        row, head = self.handed_back()
        row["comments"].append(comment(f"Evidence: copy proof at {head}"))
        self.assertNotIn("merge", self.landing_calls())
        with patch("fleet.github.landing.gh", return_value=SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")):
            self.assertIn(f"gate pending: copy proof (head {head[:10]})",
                          [item["reason"] for item in self.check()["decisions"]])
        row["comments"].append(comment(f"Ruling: copy proof gate cleared for {head}."))
        self.assertEqual(self.landing_calls(), ["checks", "ready", "merge"])
