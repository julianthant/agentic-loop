from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.store import Decision, LeaseSession, open_project
from fleet.tracking.api import Project, Tracking

from .fakes import FakePoller

REPO = "team/project"
REF = {"repository": "team/other", "number": 9}


class AttentionTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.poller = FakePoller()
        self.sources = self.poller.snapshot(REPO)
        self.poller.snapshot = lambda repo: self.sources
        self.row = self.sources["issues"]["data"][7]
        self.row.update(state="open", labels=[{"name": "wait:operator"}])
        self.detail = self.sources["issue_details"]["data"][7]
        self.card = self.detail["cards"][0]
        self.card.update(stage={"name": "Needs you"}, step={"text": "Waiting on: operator"})
        self.tracking = Tracking({REPO: Project(root / "project.sqlite3")}, self.poller,
                                 accounts_database=root / "accounts.sqlite3")
        self.store = self.enterContext(open_project(self.tracking.project(REPO).database))
        self.session = LeaseSession("worker", "pane", "local", "", "codex/model/high", "normal")
        self.store.open_lease(7, "coder", repository=REPO, stage="Coding", session=self.session)

    def ask(self, name, *, link=False):
        self.store.open_question(name, "worker")
        self.tracking.decisions.add(Decision(name, "question", "worker", "Question", name + "?", 1, "forward-" + name))
        if link:
            self.store.settle_hold(7, self.store.begin_link(7, name), True)

    def attention(self):
        listed = self.tracking.read("issues", REPO, None)["data"][0]["attention"]
        self.assertEqual(self.tracking.read("issues", REPO, 7)["data"]["attention"], listed)
        events = dict(self.tracking.event_sources())
        self.assertEqual(events["issues", REPO][0]["attention"], listed)
        return listed

    def block(self):
        self.detail["blocked_by"] = [{"repository": {"nameWithOwner": "Team/Other"}, "number": 9, "state": "OPEN"}]

    def test_linked_answer_survives_failed_wake_and_redirects_to_the_open_dependency(self):
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
        self.ask("first", link=True)
        self.assertEqual(self.attention()["state"], "operator")
        self.tracking.decisions.record_answer("forward-first", "Use the existing design.")
        answer = self.attention()
        self.assertEqual((answer["state"], answer["delivery"], answer["decisions"]), ("answered", "relay", []))
        self.store.question_delivered("first", "worker")
        [lease] = self.store.list_leases()
        token = self.store.claim_answer_prompt(lease)
        self.assertIsNotNone(token)
        self.store.finish_answer_prompt(token, sent=False)
        self.assertEqual(self.attention()["delivery"], "pending")
        self.block()
        waiting = self.attention()
        self.assertEqual((waiting["state"], waiting["blockers"], waiting["decisions"]), ("waiting", [REF], []))
        self.assertEqual(waiting["delivery"], "pending")
