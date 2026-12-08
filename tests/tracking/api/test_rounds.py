from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.store import LeaseSession, open_project
from fleet.tracking.api import Project, Tracking

from .test_api import FakePoller


class RoundPayloadTest(TestCase):
    def test_issues_keep_linked_merge_evidence_with_stale_cached_pull(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repo = "team/project"
        poller = FakePoller()
        snapshot = poller.snapshot(repo)
        snapshot["issue_details"]["data"][7]["pull_requests"] = [
            {"number": 19, "state": "MERGED", "repository": {"nameWithOwner": repo}}
        ]
        tracking = Tracking({repo: Project(Path(directory.name) / "project.sqlite3")}, poller)

        with patch.object(poller, "snapshot", return_value=snapshot):
            for state in ("open", "closed"):
                with self.subTest(state=state):
                    cached = {"number": 19, "state": state, "merged_at": None, "title": "Task pull"}
                    snapshot["pulls"]["data"] = {19: cached}
                    [row] = tracking.read("issues", repo, None)["data"]
                    self.assertEqual(row["pull_request"], cached | {"state": "MERGED"})

    def test_issues_carry_the_stored_round(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tracking = Tracking({
            name: Project(Path(directory.name) / f"{index}.sqlite3")
            for index, name in enumerate(("team/project", "team/other"))
        }, FakePoller())

        def rounds(repo):
            return [tracking.read("issues", repo, None)["data"][0]["round"],
                    tracking.read("issues", repo, 7)["data"]["round"]]

        self.assertEqual(rounds("team/project"), [None, None])
        with open_project(tracking.project("team/project").database) as store:
            store.open_lease(7, "coder", repository="team/project", stage="Coding",
                             session=LeaseSession("dispatch", "terminal", "local", "", "codex/model/high", "normal"))
            store.complete_round("team/project", 7, dispatch="dispatch", terminal="terminal",
                                 branch="task/x", worktree="worktree", blocked="No access")
        expected = {"state": "coding", "ci_rounds": 0, "fix_rounds": 0, "blocked": "No access",
                    "asking": False, "hold": None}
        self.assertEqual(rounds("team/project"), [expected, expected])
        self.assertEqual(rounds("team/other"), [None, None])

        with open_project(tracking.project("team/project").database) as store:
            store.open_lease(7, "coder", repository="team/project", stage="Coding",
                             session=LeaseSession("next", "terminal-2", "local", "", "codex/model/high", "normal"))
            store.open_question("msg", "next")
            store.settle_hold(7, store.begin_link(7, "msg"), True)
        asked = expected | {"blocked": None, "asking": True, "hold": "question"}
        self.assertEqual(rounds("team/project"), [asked, asked])
        with open_project(tracking.project("team/project").database) as store:
            store.question_delivered("msg", "next")
        answered = asked | {"asking": False}
        self.assertEqual(rounds("team/project"), [answered, answered])
