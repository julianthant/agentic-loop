from fleet.loop.run.batch_admission import candidates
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
