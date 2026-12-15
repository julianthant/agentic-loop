from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.batch_admission import admit, candidates
from fleet.store import open_project

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import run


class BatchAdmissionTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.review_push()
        self.draft("CLEAN")
        self.pr.update(state="OPEN", title="Reviewed task evidence", body="Closes #1\n\nReviewed task evidence.")
        self.row = self.tracking.rows[0]
        self.row.update(labels=[], comments=[])
        self.row["body"] += "\nOwned paths: task.txt\nGate: none"
        self.store = self.enterContext(open_project(self.project.database))
        self.store.record_owned(1, "pr", "", "16")

    def members(self):
        return candidates(self.loop, self.project, self.store, self.base)

    def test_requires_positive_evidence_for_the_exact_owned_pull(self):
        [member] = self.members()
        self.assertEqual((member["issue"], member["head"], member["pull"]), (1, self.reviewed, 16))
        for field, value in (("number", 17), ("state", "CLOSED"), ("headRefOid", self.base),
                             ("baseRefName", "other"), ("headRefName", "other"), ("body", "old"),
                             ("title", "old"), ("headRepository", None)):
            with self.subTest(field=field):
                prior = self.pr.copy()
                self.pr[field] = value
                self.assertEqual(self.members(), [])
                self.pr = prior
        self.runs(run(self.reviewed, conclusion="failure"))
        self.assertEqual(self.members(), [])
        self.runs()
        self.assertEqual(self.members(), [])

    def reserve(self):
        return self.store.start_batch(REPO, self.base, self.members(), "cut")

    def check_batch(self, batch):
        return admit(self.loop, self.project, self.store, batch)

    def test_disarms_before_assembly_and_holds_on_rearm_before_merge(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        batch = self.reserve()
        with patch("fleet.github.landing.LandingPulls.cli",
                   side_effect=lambda *args: self.pr.update(autoMergeRequest=None)) as cli:
            admitted = self.check_batch(batch)
            self.assertEqual(admitted["stage"], "admitted")
            tested = self.store.update_batch(admitted, stage="tested", built_head="a" * 40)
            self.pr["autoMergeRequest"] = {"enabledAt": "later"}
            self.assertIsNone(self.check_batch(tested))
            cli.assert_called_once_with("merge", 16, "--disable-auto")
        held = self.store.landing_batch()
        self.assertEqual(held["members"], batch["members"])
        self.assertTrue(held["blockers"])
        self.pr["autoMergeRequest"] = None
        self.assertEqual(self.check_batch(held)["stage"], "merge_ready")

    def test_lost_reply_needs_positive_confirmation_and_never_replays_the_write(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        batch = self.reserve()
        with patch("fleet.github.landing.LandingPulls.cli", side_effect=GitHubError("lost")) as cli:
            self.assertIsNone(self.check_batch(batch))
            self.assertIsNone(self.check_batch(self.store.landing_batch()))
            self.assertEqual(cli.call_count, 1)
        self.pr.pop("autoMergeRequest")
        self.assertIsNone(self.check_batch(self.store.landing_batch()))
        self.pr["autoMergeRequest"] = None
        self.assertEqual(self.check_batch(self.store.landing_batch())["stage"], "admitted")

    def test_both_passes_reject_drift_or_missing_evidence(self):
        batch = self.reserve()
        for stage in ("reserved", "tested"):
            for change in ({"state": "closed"}, {"labels": [{"name": "held"}]}, {"blocked_by_stale": True},
                           {"blocked_by": [{"number": 2, "state": "OPEN"}]}, {"comments": None},
                           {"body": self.row["body"].replace("Gate: none", "Gate: operator")},
                           {"body": self.row["body"].replace("task.txt", "other.txt")}):
                with self.subTest(stage=stage, change=change), patch.dict(self.row, change):
                    self.assertIsNone(self.check_batch(batch))
                    batch = self.store.landing_batch()
                    self.assertTrue(batch["blockers"])
            self.runs()
            self.assertIsNone(self.check_batch(batch))
            self.runs(run(self.reviewed, conclusion="success"))
            passed = self.check_batch(self.store.landing_batch())
            if stage == "reserved":
                batch = self.store.update_batch(passed, stage="tested", built_head="a" * 40)
            else:
                self.assertEqual(passed["stage"], "merge_ready")

    def test_stale_revision_or_conflicting_ownership_cannot_write(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        batch = self.reserve()
        current = self.store.update_batch(batch, attempt=1)
        with patch("fleet.github.landing.LandingPulls.cli") as cli:
            self.assertIsNone(self.check_batch(batch))
            self.assertEqual(self.store.landing_batch(), current)
            self.store.record_owned(2, "pr", "", "16")
            self.assertIsNone(self.check_batch(current))
            cli.assert_not_called()
