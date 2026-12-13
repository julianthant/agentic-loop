import io
import json
import os
import re
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from threading import Thread
from unittest.mock import patch

from fleet.cli import main
from fleet.cli.track import api
from fleet.github.checkout import git
from fleet.loop.decide import Ticket
from fleet.loop.run.inputs import TrackingClient, TrackingError
from fleet.loop.run.rounds import plan
from fleet.orca import OrcaError
from fleet.orca.lease_hook import lifecycle_event
from fleet.store import open_project
from fleet.store.tickets import TICKETS_SCHEMA, TicketRound
from fleet.tracking.api import Project as TrackedProject, Tracking, make_server
from tests.tracking.api.test_api import FakePoller

from .support import REPO, ROUTE, LoopCase, row

SHA = "1" * 40
BRANCH = "task/a"
FAILURE = "AssertionError: expected the saved value"


class RoundPlanTest(LoopCase):
    def test_each_stored_state_has_an_action_a_named_wait_or_an_idle_flag(self):
        expected = {
            "coding": "idle", "ci_pending": "task CI", "ci_failed": "ci_retry", "ci_green": "review",
            "reviewing": "idle", "fix": "fix_round", "push": "landing", "landing": "landing",
            "landing_retry": "landing_retry", "landing_check": "landing",
        }
        check = re.search(r"CHECK \(state IN \(([^)]+)\)\)", TICKETS_SCHEMA)[1]
        self.assertEqual(set(re.findall(r"'([^']+)'", check)), expected.keys())
        self.open_lease(age=0)
        lease = self.leases()
        ticket = Ticket(1, True, "In Progress", "M1", type="Task")
        for state, disposition in expected.items():
            round_state = TicketRound(REPO, 1, state, SHA, BRANCH, "/worktree", 1, "normal", 1000,
                                      "mac", "dispatch", "terminal", None, None, coder_route=ROUTE)
            for leases in ([], lease):
                with self.subTest(state=state, leased=bool(leases)):
                    pending, actions, flags = plan({1: ticket}, {1: round_state}, leases, now=1961)
                    if leases and state == "push":
                        self.assertEqual((pending, actions), ([], []))
                        self.assertEqual([flag["reason"] for flag in flags], ["landing waits for the ticket's lease to end"])
                    elif leases:
                        self.assertEqual((pending, actions, flags), ([], [], []))
                    elif disposition in ("task CI", "landing"):
                        self.assertEqual((pending, actions, flags), ([round_state], [], []))
                    elif disposition == "idle":
                        self.assertEqual((pending, actions), ([], []))
                        self.assertEqual([flag["reason"] for flag in flags], [f"idle round: {state} for 16 min"])
                    else:
                        self.assertEqual(([action.kind for action in actions], pending, flags), ([disposition], [], []))


def run(sha=SHA, branch=BRANCH, conclusion="failure", number=101, **fields):
    return {"id": number, "run_number": number, "run_attempt": 1, "head_sha": sha, "head_branch": branch,
            "path": ".github/workflows/ci.yml", "status": "completed", "conclusion": conclusion} | fields


class RoundPoller(FakePoller):
    branch = BRANCH

    def issue(self, repository, number, *, caller="issues"):
        return row(number, status="In Progress", body=f"Branch: `{self.branch}`"), {"cards": []}

    def commit_runs(self, repository, sha, deadline):
        return {"data": {101: run(sha)}, "stale": False, "error": None}


class RoundCase(LoopCase):
    def setUp(self):
        super().setUp()
        self.worktree = self.dir / "worktree"
        self.worktree.mkdir()
        self.assertEqual(git(self.worktree, "init", "-b", BRANCH)[0], 0)
        self.orcas["mac"].worktrees[BRANCH] = str(self.worktree)
        self.progress = self.project.root / "roadmap" / "tickets" / "1" / "progress.md"
        self.progress.parent.mkdir(parents=True)
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=0)
        self.enterContext(patch.object(self.orcas["mac"], "worker_state", side_effect=self.worker_state))
        self.tracking.commit_runs = lambda repo, sha: self.tracking.workflow_runs
        self.tracking.ci_errors = self.ci_errors
        self.reports = []
        self.remote_head = self.enterContext(patch("fleet.github.client.GitHub.branch_head", return_value=SHA))
        no_pulls = {"repository": {"pullRequests": {"nodes": []}}}
        self.enterContext(patch("fleet.github.client.GitHub.graphql", return_value=no_pulls))
        self.poller = RoundPoller()
        api_state = Tracking({REPO: TrackedProject(self.project.database)}, self.poller, accounts_database=self.accounts.path)
        server = make_server(("127.0.0.1", 0), api_state)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def worker_state(self, dispatch, *, terminal=None):
        for worker in self.orcas["mac"].workers:
            if worker["dispatchId"] == dispatch and worker["state"] == "ready":
                return {"projection": {"liveness": {"verdict": "live"}}}
        raise OrcaError("worker-show failed", "dispatch_not_found")

    def make_parkable(self, tokens=10_000):
        original = self.leases()[0].session
        orca = self.orcas["mac"]

        def status(dispatch, *, terminal=None):
            if dispatch == original.dispatch and ("close_terminal", {"terminal": original.terminal}) not in orca.calls:
                return {"projection": {"liveness": {"verdict": "live"}}}
            return self.worker_state(dispatch, terminal=terminal)

        orca.worker_state.side_effect = status
        self.transcript = self.dir / "provider-session.jsonl"
        self.write_context(tokens)
        return original

    def write_context(self, tokens, provider_session="provider-session"):
        usage = {"last_token_usage": {"input_tokens": tokens}}
        self.transcript.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": usage}})
                                   + "\n", encoding="utf-8")
        [lease] = self.leases()
        session = lease.session
        event = lifecycle_event({"hook_event_name": "UserPromptSubmit", "model": session.route.split("/")[1],
                                 "session_id": provider_session, "transcript_path": str(self.transcript)})
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            api("leases", {"action": "update", "role": "coder", "dispatch": session.dispatch,
                           "terminal": session.terminal, "event": event}, repo=REPO, number=1)

    def ci_errors(self, repo, sha, cursor=None):
        self.reports.append((repo, sha))
        return {"next": None, "incomplete": [], "jobs": [
            {"run_id": 101, "name": "checks", "errors": [FAILURE], "error": None},
            {"run_id": 201, "name": "unrelated", "errors": ["wrong branch error"], "error": None},
        ]}

    def invoke(self, *args, owner=None):
        dispatch, terminal = owner or ("ctx_old_1", "term_old_1")
        env = {"FLEET_REPO": REPO, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder", "FLEET_API_URL": self.url,
               "FLEET_PROJECT": str(self.project.root), "FLEET_DISPATCH_ID": dispatch,
               "ORCA_TERMINAL_HANDLE": terminal, "FLEET_DB": ""}
        with (patch.dict(os.environ, env), patch("pathlib.Path.cwd", return_value=self.worktree),
              patch("fleet.loop.run.blocked.load_machine", return_value=self.loop.machine),
              patch("fleet.orca.Orca.call", side_effect=lambda *args: self.orcas["mac"].close_terminal(args[3])),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(output)):
            try:
                code = main(["done", *args])
            except SystemExit as error:
                code = error.code
        return code, output.getvalue()

    def push(self, sha=SHA, *, owner=None):
        self.progress.write_text(f"Resume the tests here. Pushed `{sha}`.\n", encoding="utf-8")
        self.remote_head.return_value = sha
        code, output = self.invoke("--pushed", sha, owner=owner)
        self.assertEqual(code, 0, output)

    def ticket(self):
        with open_project(self.project.database) as store:
            return store.ticket_rounds(REPO)[1]

    def runs(self, *runs):
        self.tracking.workflow_runs = {str(item["id"]): item for item in runs}

    def starts(self):
        return [call for verb, call in self.orcas["mac"].calls if verb == "start_worker"]


class CodingRoundsTest(RoundCase):
    def test_pushed_red_starts_one_round_in_the_same_worktree_with_failed_job_errors(self):
        self.push()
        self.assertEqual((self.ticket().state, self.leases()), ("ci_pending", []))
        self.runs(run(), run(branch="feasibility/a", number=201))
        for _ in range(4):
            self.check()
        [started] = self.starts()
        self.assertEqual(started["worktree"], str(self.worktree))
        self.assertIn("Resume the tests here", started["brief"])
        self.assertIn(FAILURE, started["brief"])
        self.assertNotIn("wrong branch error", started["brief"])
        self.assertEqual(self.reports, [(REPO, SHA)])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("coding", 1))
        self.assertEqual(len(self.leases()), 1)

    def test_cancelled_ci_without_another_attempt_raises_one_decision(self):
        self.push()
        self.runs(run(conclusion="cancelled"))
        for _ in range(3):
            result = self.check()
        [decision] = result["decisions"]
        self.assertIn("cancelled", decision["reason"])
        self.assertIn("101", decision["reason"])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_failed", 0))
        self.assertEqual((self.leases(), self.starts()), ([], []))

    def test_retry_repairs_a_partial_card_write_for_the_current_coder(self):
        self.push()
        self.tracking.rows[0]["card"].update(stage={"name": "CI running"}, agent={"text": "previous route"})
        self.runs(run())
        self.check()
        write_card = self.tracking.write_card

        def fail_agent(repo, issue, field, value):
            if field == "agent":
                raise TrackingError("card write failed")
            write_card(repo, issue, field, value)

        with patch.object(self.tracking, "write_card", fail_agent):
            self.check()
        [lease] = self.leases()
        with open_project(self.project.database) as store:
            store.set_stage(1, "coder", "Fixing", None)
        self.check()
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.leases()[0].session, lease.session)
        self.assertEqual(self.tracking.rows[0]["card"], {
            "status": {"name": "In Progress"}, "stage": {"name": "Fixing"}, "agent": {"text": lease.session.route},
        })

    def test_closed_ticket_discards_its_unleased_round(self):
        self.push()
        self.tracking.rows[0]["state"] = "closed"
        self.check()
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
        self.assertEqual((self.leases(), self.starts(), self.reports), ([], [], []))

    def test_commit_runs_http_query_reaches_the_commit_poller(self):
        tracking = TrackingClient(self.url)
        self.assertEqual(tracking.runs(REPO), {})
        self.assertEqual(tracking.commit_runs(REPO, SHA), {"101": run()})

    def test_coder_terminal_disappearing_restarts_the_same_round(self):
        self.push()
        self.runs(run())
        self.check()
        self.check()
        original = self.leases()[0]
        self.orcas["mac"].workers[0]["state"] = "stopped"
        for _ in range(3):
            self.check()
        [replacement] = self.leases()
        self.assertNotEqual(replacement.session.dispatch, original.session.dispatch)
        self.assertEqual((replacement.restarts, self.ticket().ci_rounds), (1, 1))
        self.assertEqual(len(self.starts()), 2)
        self.assertTrue(all(start["worktree"] == str(self.worktree) and FAILURE in start["brief"]
                            for start in self.starts()))

    def test_restarting_a_round_on_a_drifted_checkout_launches_nothing_until_it_recovers(self):
        self.push()
        self.runs(run())
        self.check()
        self.check()
        orca = self.orcas["mac"]
        ensured = sum(verb == "ensure_worktree" for verb, _ in orca.calls)
        orca.checkouts[str(self.worktree)] = "feasibility/startup"
        orca.workers[0]["state"] = "stopped"
        for delay in (0, 61, 121):
            self.clock.now += delay
            self.check()
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(sum(verb == "ensure_worktree" for verb, _ in orca.calls), ensured)
        [flag] = [flag for flag in self.loop.check()["decisions"] if flag.get("kind") == "worktree_drift"]
        self.assertEqual((flag["issue"], flag["branch"]), (1, BRANCH))
        for named in ("feasibility/startup", str(self.worktree)):
            self.assertIn(named, flag["reason"])
        del orca.checkouts[str(self.worktree)]
        for delay in (241, 0, 0):
            self.clock.now += delay
            self.check()
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual([flag for flag in self.loop.check()["decisions"] if flag.get("kind") == "worktree_drift"], [])

    def test_repeating_done_does_not_rewind_settled_ci_or_increase_rounds(self):
        self.push()
        before = self.ticket()
        self.push()
        self.assertEqual(self.ticket(), before)
        self.runs(run(conclusion="success"))
        self.check()
        self.push()
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, self.leases()), ("ci_green", 0, []))

    def test_other_branch_same_sha_and_older_workflow_attempt_do_not_settle_ci(self):
        self.push()
        self.runs(run(branch="feasibility/a", conclusion="success"), run(number=102),
                  run(number=103, status="queued", conclusion=None),
                  run(number=104, path=".github/workflows/other.yml", conclusion="success"))
        self.check()
        self.assertEqual((self.ticket().state, self.leases(), self.starts()), ("ci_pending", [], []))

    def test_feasibility_ticket_uses_its_own_branch_for_the_handoff_and_ci(self):
        self.poller.branch = "feasibility/a"
        self.tracking.rows[0]["body"] = "Branch: `feasibility/a`"
        self.progress.write_text(SHA, encoding="utf-8")
        code, output = self.invoke("--pushed", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("branch does not match the open ticket", output)
        self.assertEqual(git(self.worktree, "checkout", "--orphan", self.poller.branch)[0], 0)
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        self.assertEqual(self.ticket().state, "ci_pending")
        self.runs(run(branch=self.poller.branch, number=102, conclusion="success"))
        self.check()
        self.assertEqual((self.ticket().state, self.leases(), self.starts()), ("ci_green", [], []))

    def test_feasibility_ticket_can_hand_off_a_blocker(self):
        self.poller.branch = "feasibility/a"
        self.assertEqual(git(self.worktree, "checkout", "--orphan", self.poller.branch)[0], 0)
        code, output = self.invoke("--blocked", "Waiting for the dependency owner")
        self.assertEqual(code, 0, output)
        self.assertEqual((self.ticket().blocked, self.leases()), ("Waiting for the dependency owner", []))

    def test_live_legacy_coder_lease_blocks_loop_ci(self):
        self.push()
        self.open_lease(age=0)
        self.runs(run())
        self.check()
        self.assertEqual((self.ticket().state, len(self.leases()), self.starts()), ("ci_pending", 1, []))
        self.assertEqual(self.reports, [])

    def stop_at_three_red_rounds(self):
        owner = None
        for index in range(1, 4):
            sha = str(index) * 40
            self.push(sha, owner=owner)
            self.runs(run(sha))
            for _ in range(3):
                result = self.check()
            if index < 3:
                [lease] = self.leases()
                owner = (lease.session.dispatch, lease.session.terminal)
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_failed", 3))
        self.assertEqual((self.leases(), len(self.starts())), ([], 2))
        self.assertEqual([entry["reason"] for entry in result["decisions"]], ["stuck: 3 red CI rounds"])

    def test_three_red_rounds_create_one_decision_and_no_fourth_coder(self):
        self.stop_at_three_red_rounds()

    def test_later_trusted_ci_ruling_starts_one_retry_and_clears_the_decision(self):
        self.stop_at_three_red_rounds()
        issue = self.tracking.rows[0]
        settled_at = int(self.ticket().updated_at)
        reset = "Ruling: retry after correcting the CI environment\nResets: CI count"

        def comment(body, at, author="OWNER"):
            return {"body": body, "author_association": author,
                    "created_at": datetime.fromtimestamp(at, timezone.utc).isoformat()}

        issue["comments"] = [
            comment(reset, settled_at - 1),
            comment(reset, settled_at + 1, "NONE"),
            comment("Ruling: retry when ready", settled_at + 2),
            comment("Ruling: reset FIX rounds\nResets: FIX count", settled_at + 3),
            comment("Ruling: retry when ready\nScope only\nResets: CI count", settled_at + 4),
        ]
        self.clock.now = settled_at + 6
        self.check()
        self.assertEqual([item["reason"] for item in self.check()["decisions"]], ["stuck: 3 red CI rounds"])
        self.assertEqual(len(self.starts()), 2)

        issue["comments"].append(comment(reset, settled_at + 5))
        with patch.object(self.tracking, "fresh_issue", return_value=issue | {"comments": []}):
            self.check()
            self.assertEqual(self.ticket().ci_rounds, 3)
        self.check()
        resumed = self.check()
        self.assertEqual([action["attempt"] for action in resumed["actions"] if action["kind"] == "ci_retry"], [0])
        self.assertEqual(resumed["decisions"], [])
        self.check()
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, len(self.starts())), ("coding", 0, 3))
        self.assertIn(FAILURE, self.starts()[-1]["brief"])

    def test_ci_ruling_resets_the_shared_landing_counter(self):
        self.push()
        with open_project(self.project.database, clock=self.clock) as store:
            current = store.ticket_round(REPO, 1)
            self.assertTrue(store.enter_landing(current, "landing_retry", notes="Resolve the landing failure."))
            for _ in range(2):
                current = store.ticket_round(REPO, 1)
                self.assertTrue(store.settle_landing(current, "landing_retry", notes=current.notes))
        self.assertEqual([item["reason"] for item in self.check()["decisions"]], ["stuck: 3 CI or landing rounds"])
        self.clock.now += 2
        self.tracking.rows[0]["comments"] = [{
            "body": "Ruling: retry landing\nResets: CI count", "author_association": "MEMBER",
            "created_at": datetime.fromtimestamp(self.clock.now, timezone.utc).isoformat(),
        }]
        for _ in range(4):
            result = self.check()
        self.assertEqual(result["decisions"], [])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, self.ticket().source), ("coding", 0, "landing"))
        [started] = self.starts()
        self.assertIn("Resolve the landing failure.", started["brief"])

    def test_done_refuses_unrecorded_sha_and_nonremote_head(self):
        self.assertEqual(self.invoke("--pushed", SHA)[0], 1)
        self.progress.write_text(SHA, encoding="utf-8")
        self.remote_head.return_value = "2" * 40
        self.assertEqual(self.invoke("--pushed", SHA)[0], 1)
        self.assertEqual(len(self.leases()), 1)
        self.assertFalse(self.starts())

    def test_wrong_session_cannot_release_the_lease(self):
        self.progress.write_text(SHA, encoding="utf-8")
        self.assertEqual(self.invoke("--pushed", SHA, owner=("ctx_unknown", "term_unknown"))[0], 1)
        self.assertEqual(len(self.leases()), 1)

    def test_done_blocked_releases_owner_and_surfaces_reason_once(self):
        reason = "Waiting for the dependency owner"
        code, output = self.invoke("--blocked", reason)
        self.assertEqual(code, 0, output)
        for _ in range(3):
            result = self.check()
        self.assertEqual((self.leases(), self.starts()), ([], []))
        self.assertEqual([entry["reason"] for entry in result["decisions"]], [reason])
