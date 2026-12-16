from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from fleet.store import Decision, LeaseSession, open_project
from fleet.tracking.api import Project, Tracking

from .test_api import FakePoller, TrackingHTTPTest


class SameHeadHTTPTest(TestCase):
    setUp = TrackingHTTPTest.setUp
    request = TrackingHTTPTest.request
    repo = "team/project"
    url_path = "/api/leases?repo=team/project&number=7"
    sha = "a" * 40
    branch = "task/x"
    run_url = "https://github.test/actions/runs/12"

    def handback(self, status="completed", conclusion="success", *, fix=False, previous_state="ci_failed"):
        project = replace(self.tracking.project(self.repo), task_ci_workflow="ci.yml")
        self.tracking.projects[self.repo] = project
        snapshot = self.poller.snapshot(self.repo)
        issue = snapshot["issues"]["data"][7] | {"state": "open", "body": "Branch: `task/x`"}
        self.poller.issue = lambda repo, number, *, caller: (issue, snapshot["issue_details"]["data"][number])
        first = LeaseSession("first", "pane-first", "local", "", "codex/model/high", "normal")
        second = replace(first, dispatch="second", terminal="pane-second", route="claude/model/high")
        first_head = self.sha if fix else "b" * 40
        with open_project(project.database) as store:
            store.open_lease(7, "coder", repository=self.repo, stage="Coding", session=first)
            store.complete_round(self.repo, 7, dispatch=first.dispatch, terminal=first.terminal,
                                 branch=self.branch, worktree="/tree", pushed=first_head)
            pending = store.ticket_round(self.repo, 7)
            store.settle_round_ci(pending, "ci_green")
            current = store.ticket_round(self.repo, 7)
            legacy = [("FIX", "Add the missing regression.", "https://github.test/comment")]
            self.assertEqual(store.reconcile_verdict(current, first_head, legacy), "settled")
            current = store.ticket_round(self.repo, 7)
            if not fix:
                retry = replace(first, dispatch="retry", terminal="pane-retry")
                self.assertTrue(store.open_round_lease(current, retry, managed=False, base=first_head))
                store.complete_round(self.repo, 7, dispatch=retry.dispatch, terminal=retry.terminal,
                                     branch=self.branch, worktree="/tree", pushed=self.sha)
                pending = store.ticket_round(self.repo, 7)
                if previous_state != "ci_pending":
                    ci_state = "ci_green" if previous_state == "push" else previous_state
                    self.assertTrue(store.settle_round_ci(pending, ci_state))
                current = store.ticket_round(self.repo, 7)
                if previous_state == "push":
                    legacy = [("PUSH", "Ready to land.", "https://github.test/comment")]
                    self.assertEqual(store.reconcile_verdict(current, self.sha, legacy), "settled")
                    current = store.ticket_round(self.repo, 7)
            if fix or previous_state == "ci_failed":
                self.assertTrue(store.open_round_lease(current, second, managed=False, base=self.sha))
            else:
                store.open_lease(7, "coder", repository=self.repo, stage="Coding", session=second)
            self.before = store.ticket_round(self.repo, 7)
            self.assertEqual(self.before.state, "coding" if fix or previous_state == "ci_failed" else previous_state)
            self.assertEqual((self.before.ci_rounds, self.before.fix_rounds),
                             (int(not fix and previous_state == "ci_failed"), 1))
        run = {"id": 12, "run_number": 12, "head_sha": self.sha, "head_branch": self.branch,
               "path": ".github/workflows/ci.yml", "status": status, "conclusion": conclusion,
               "html_url": self.run_url}
        self.poller.commit_runs = Mock(return_value={"data": {
            12: run,
            13: run | {"run_number": 13, "conclusion": "failure", "path": ".github/workflows/other.yml"},
            14: run | {"run_number": 14, "conclusion": "failure", "head_sha": "b" * 40},
            15: run | {"run_number": 15, "conclusion": "failure", "head_branch": "task/other"},
        }, "error": None, "stale": False})
        with patch("fleet.tracking.api.leases.GitHub", autospec=True) as github:
            github.return_value.branch_head.return_value = self.sha
            request = {
                "action": "done", "role": "coder", "branch": self.branch, "worktree": "/tree",
                "dispatch": second.dispatch, "terminal": second.terminal, "pushed": self.sha,
            }
            self.result = self.request(self.url_path, request)
            github.return_value.branch_head.assert_called_once_with(self.repo, self.branch)
            self.assertEqual(len(github.return_value.method_calls), 1)
            if self.result[0] == 200:
                self.poller.commit_runs.side_effect = AssertionError("A parked coder's retry must reuse the receipt")
                self.assertEqual(self.request(self.url_path, request), self.result)
        with open_project(project.database) as store:
            self.after = store.ticket_round(self.repo, 7)
            self.leases = store.list_leases()

    def assert_accepted(self, state):
        self.assertEqual(self.result, (200, {"completed": True}))
        self.assertEqual(self.after.state, state)
        self.assertEqual((self.after.ci_rounds, self.after.fix_rounds),
                         (self.before.ci_rounds, self.before.fix_rounds))
        self.assertEqual(self.after.coder_route, self.before.coder_route)
        self.assertFalse(self.leases)
        [read] = self.poller.commit_runs.call_args_list
        self.assertEqual(read.args[:2], (self.repo, self.sha))

    def test_same_head_reuses_green_ci(self):
        self.handback()
        self.assert_accepted("ci_green")

    def test_same_head_waits_for_running_ci(self):
        self.handback(status="in_progress", conclusion=None)
        self.assert_accepted("ci_pending")

    def test_fresh_coder_reuses_green_ci_from_a_pending_round(self):
        self.handback(previous_state="ci_pending")
        self.assert_accepted("ci_green")

    def test_fresh_coder_waits_for_active_ci_from_a_green_round(self):
        self.handback(status="in_progress", conclusion=None, previous_state="ci_green")
        self.assert_accepted("ci_pending")

    def test_fresh_coder_is_refused_when_ci_turns_red(self):
        self.handback(conclusion="failure", previous_state="ci_green")
        self.assertEqual(self.result[0], 409)
        self.assertIn(self.run_url, self.result[1]["error"])
        self.assertEqual(self.after, self.before)
        self.assertEqual(len(self.leases), 1)

    def test_fresh_coder_cannot_reset_a_routed_push_verdict(self):
        self.handback(previous_state="push")
        self.assertEqual(self.result[0], 409)
        self.assertEqual(self.after, self.before)
        self.assertEqual(len(self.leases), 1)
        self.poller.commit_runs.assert_not_called()

    def test_same_head_red_ci_refuses_and_names_the_run(self):
        self.handback(conclusion="failure")
        self.assertEqual(self.result[0], 409)
        self.assertIn(self.run_url, self.result[1]["error"])
        self.assertEqual(self.after, self.before)
        self.assertEqual(len(self.leases), 1)

    def test_same_head_with_fix_verdict_requires_a_new_head(self):
        self.handback(fix=True)
        self.assertEqual(self.result[0], 409)
        self.assertIn("must push a new head", self.result[1]["error"])
        self.assertEqual(self.after, self.before)
        self.assertEqual(len(self.leases), 1)
        self.poller.commit_runs.assert_not_called()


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
                    "asking": False, "hold": None, "waits_on": [], "needs_person": False}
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

    def test_issues_carry_open_questions_without_a_round(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        tracking = Tracking({"team/project": Project(root / "project.sqlite3")}, FakePoller(),
                            accounts_database=root / "accounts.sqlite3")

        def waiting():
            listed = tracking.read("issues", "team/project", None)["data"][0]["waiting"]
            self.assertEqual(tracking.read("issues", "team/project", 7)["data"]["waiting"], listed)
            return listed

        self.assertIsNone(waiting())
        with open_project(tracking.project("team/project").database) as store:
            store.open_lease(7, "coder", repository="team/project", stage="Coding",
                             session=LeaseSession("dispatch", "terminal", "local", "", "codex/model/high", "normal"))
            store.open_question("msg", "dispatch")
        self.assertEqual(waiting(), {"questions": [{"id": "msg", "text": None}], "question_hold": False})

        tracking.decisions.add(Decision("msg", "question", "dispatch", "Question", "Which table?", 1.0, "forward"))
        with open_project(tracking.project("team/project").database) as store:
            store.settle_hold(7, store.begin_link(7, "msg"), True)
        self.assertEqual(waiting(), {"questions": [{"id": "msg", "text": "Which table?"}], "question_hold": True})

        tracking.decisions.record_answer("forward", "The first")
        self.assertEqual(waiting(), {"questions": [], "question_hold": True})
        with open_project(tracking.project("team/project").database) as store:
            store.question_delivered("msg", "dispatch")
        self.assertEqual(waiting(), {"questions": [], "question_hold": True})
