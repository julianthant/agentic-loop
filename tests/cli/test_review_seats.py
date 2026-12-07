from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fleet.loop.run import Loop, Project
from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountsStore
from fleet.tracking.api import Project as TrackedProject, Tracking
from tests.cli.test_review import CODER, REPO, SHA, CommandCase
from tests.loop.run.support import MACHINE, FakeTracking, quiet_pull, row


SONNET = "claude/claude-sonnet-5-5/medium"


class ReviewerSeatTest(CommandCase):
    def test_starts_one_reviewer_on_the_next_model_of_the_tier(self):
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual((start["agent"], start["model"], start["effort"]), ("claude", "claude-sonnet-5-5", "medium"))
        self.assertEqual(start["title"], "#14 reviewer · claude-sonnet-5-5")
        self.assertEqual((start["run"], start["account"]), ("run_fleet", "cl1"))
        self.assertIn("fleet verdict PUSH|FIX", start["brief"])
        self.assertIn("Run `fleet` commands directly", start["brief"])
        row = self.tracking.lease("reviewer")
        self.assertEqual((row["commit"], row["stage"]), (SHA, "Reviewing"))
        self.assertEqual(row["session"], {"dispatch": "ctx_reviewer1", "terminal": "pane-reviewer1", "host": "mac",
                                          "account": "cl1", "route": "claude/claude-sonnet-5-5/medium",
                                          "tier": "normal"})
        bound = AccountsStore(Path(self.config) / "accounts.sqlite3").read_worker_environment(row["session"]["terminal"])
        values = bound["values"]
        self.assertEqual((values["FLEET_REPO"], values["FLEET_ISSUE"], values["FLEET_ROLE"], values["FLEET_DB"],
                          values["FLEET_DISPATCH_ID"]),
                         (REPO, "14", "reviewer", str(Path(self.config) / "project.sqlite3"), row["session"]["dispatch"]))

    def test_reviewer_skips_only_the_latest_coder_model(self):
        coder = self.tracking.lease("coder")
        coder["session"]["route"] = SONNET
        read = self.tracking.read

        def with_history(route):
            response = read(route)
            if route == "issues":
                response["data"]["leases"][0]["coder_routes"] = sorted([CODER["route"], SONNET]) + [SONNET]
            return response

        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

        with patch.object(self.tracking, "read", with_history):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gpt-6.2-sol"])

    def pending_reroute(self, coder_routes):
        coder = self.tracking.lease("coder")
        coder["session"] |= {"route": SONNET, "account": ""}
        coder["coder_routes"] = coder_routes

    def test_reviewer_takes_the_free_target_of_a_pending_reroute(self):
        self.pending_reroute(sorted([SONNET, CODER["route"]]) + [CODER["route"]])

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])

    def test_reviewer_waits_when_only_the_model_still_coding_is_free(self):
        self.pending_reroute(sorted([SONNET, CODER["route"]]) + [CODER["route"]])
        self.tracking.accounts[1]["available"] = False

        code, output = self.invoke("review", SHA)

        self.assertNotEqual(code, 0, output)
        self.assertIn("same model as the coder", output)
        self.assertEqual(self.orca.starts, [])

    def test_reviewer_waits_when_tracking_does_not_confirm_the_running_route(self):
        for coder_routes in (sorted([SONNET, CODER["route"]]), [SONNET], None):
            with self.subTest(coder_routes=coder_routes):
                self.pending_reroute(coder_routes)
                if coder_routes is None:
                    del self.tracking.lease("coder")["coder_routes"]

                code, output = self.invoke("review", SHA)

                self.assertEqual(code, 1, output)
                self.assertIn("no started route on record", output)
                self.assertEqual(self.orca.starts, [])

    def test_a_first_session_coder_seats_a_reviewer_of_another_model(self):
        self.tracking.lease("coder")["coder_routes"] = [CODER["route"], CODER["route"]]

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertNotEqual([start["model"] for start in self.orca.starts], [CODER["route"].split("/")[1]])
        self.assertEqual(len(self.orca.starts), 1)
        self.assertEqual(self.tracking.authors["reviewer"], CODER["route"])

    def takeover_without_a_commit(self, committed_at):
        coder = self.tracking.lease("coder")
        coder["session"] |= {"route": SONNET, "account": "cl1"}
        coder["coder_routes"] = sorted([CODER["route"], SONNET]) + [SONNET]
        self.tracking.coder_sessions = [{"route": CODER["route"], "started_at": 100.0},
                                        {"route": SONNET, "started_at": 200.0}]
        with patch("fleet.cli.review.commit_time", return_value=committed_at):
            return self.invoke("review", SHA)

    def test_a_takeover_that_pushed_nothing_may_review_the_head_it_did_not_author(self):
        code, output = self.takeover_without_a_commit(150.0)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])
        self.assertEqual(self.tracking.authors["reviewer"], CODER["route"])

    def test_the_head_author_never_reviews_its_own_head(self):
        self.tracking.accounts[1]["available"] = False

        code, output = self.takeover_without_a_commit(150.0)

        self.assertNotEqual(code, 0, output)
        self.assertIn("same model as the coder", output)
        self.assertEqual(self.orca.starts, [])

    def test_a_takeover_that_pushed_the_head_is_its_author(self):
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

        code, output = self.takeover_without_a_commit(250.0)

        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertNotEqual(self.orca.starts[0]["model"], "claude-sonnet-5-5")
        self.assertEqual(self.tracking.authors["reviewer"], SONNET)

    def test_inactive_dispatch_releases_a_fresh_reviewer_lease(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        first = self.tracking.lease("reviewer")["session"]["dispatch"]

        with patch.object(self.orca, "call", side_effect=OrcaError("dispatch inactive", code="dispatch_inactive")):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.tracking.lease("reviewer")["session"]["dispatch"], first)

    def test_an_unsettled_reserved_reviewer_cannot_replay_on_a_new_coder_model(self):
        with patch.object(self.tracking, "write", side_effect=ConnectionError("receipt lost")):
            self.assertEqual(self.invoke("review", SHA)[0], 1)
        coder = self.tracking.lease("coder")
        coder["coder_routes"] = sorted([CODER["route"], SONNET]) + [SONNET]
        coder["session"]["route"] = SONNET
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 1, output)
        self.assertIn("uses a model that held the coder lease", output)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertIsNone(self.tracking.lease("reviewer"))

    def test_codes_that_do_not_prove_a_stop_keep_a_live_lease(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        reviewer = self.tracking.lease("reviewer")

        with patch.object(self.orca, "call", side_effect=OrcaError("runtime unavailable", code="runtime_timeout")):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 1, output)
        self.assertIn("runtime unavailable", output)
        self.assertIs(self.tracking.lease("reviewer"), reviewer)
        self.assertEqual(len(self.orca.starts), 1)

    def test_closed_terminal_leaves_no_lease_when_no_valid_seat_and_retries_later(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        previous = self.orca.starts[0]["request"]
        self.tracking.accounts[1]["available"] = False

        def inspect(group, verb, *_args):
            if (group, verb) == ("orchestration", "worker-show"):
                return {"worker": {"state": "ready"}}
            if (group, verb) == ("terminal", "show"):
                return {"terminal": {"connected": False}}
            self.fail(f"Unexpected Orca call {(group, verb)}")

        with patch.object(self.orca, "call", inspect):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("no free reviewer route", output)
        self.assertIn("same model as the coder", output)
        self.assertIn("quota exhausted", output)
        self.assertIsNone(self.tracking.lease("reviewer"))

        self.tracking.accounts[1]["available"] = True
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.orca.starts[-1]["request"], previous)

    def test_closed_reviewers_unrecorded_start_does_not_replay_an_orca_request(self):
        with patch.object(self.tracking, "write", side_effect=ConnectionError("receipt lost")):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("receipt lost", output)
        self.assertIsNone(self.tracking.lease("reviewer"))
        [first] = self.orca.starts
        self.tracking.accounts[1]["available"] = False
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })
        start_worker = self.orca.start_worker

        def start(**fields):
            if fields["request"] == first["request"]:
                raise OrcaError("request_mismatch", code="request_mismatch")
            return start_worker(**fields)

        def inspect(group, verb, *_args, **_kwargs):
            if (group, verb) == ("orchestration", "request-show"):
                return {"state": "completed", "method": "orchestration.workerStart",
                        "receipt": {"state": "running", "dispatchId": "ctx_reviewer1"}}
            if (group, verb) == ("orchestration", "worker-show"):
                return {"worker": {"state": "ready", "agentTerminalHandle": "pane-reviewer1"}}
            if (group, verb) == ("terminal", "show"):
                return {"terminal": {"connected": False}}
            self.fail(f"Unexpected Orca call {(group, verb)}")

        with patch.object(self.orca, "start_worker", start), patch.object(self.orca, "call", inspect):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.orca.starts[-1]["request"], first["request"])
        self.assertEqual(self.tracking.lease("reviewer")["session"]["route"], "antigravity/gemini-4-neon-high/-")

    def test_loop_upgrades_v3_and_review_skips_only_the_latest_coder_model(self):
        root = Path(self.config)
        db = root / "project.sqlite3"
        with open_project(db) as store:
            store.open_lease(14, "coder", repository=REPO, stage="Coding", session=LeaseSession(**CODER))
            with store._connection as old:
                old.execute("DROP TRIGGER record_first_coder_route")
                old.execute("DROP TRIGGER record_next_coder_route")
                old.execute("DROP TABLE coder_routes")
                for trigger in ("confirm_first_coder_route", "confirm_next_coder_route",
                                "release_confirmed_coder_route"):
                    old.execute(f"DROP TRIGGER {trigger}")
                old.execute("DROP TABLE confirmed_coder_routes")
                old.execute("PRAGMA user_version = 3")

        project = Project(REPO, root, db, "main", {"mac": str(root)})
        loop_tracking = FakeTracking([row(14, status="In Progress")])
        accounts = AccountsStore(root / "accounts.sqlite3")
        loop = Loop([project], loop_tracking, {}, accounts, MACHINE, run="run_fleet", paused=True,
                    read_usage=lambda: None, pull=quiet_pull)
        self.assertTrue(loop.check()["paused"])
        loop.jobs.wait(5)

        with open_project(db) as store:
            coder, = store.list_leases()
            self.assertEqual(coder.coder_routes, [CODER["route"], CODER["route"]])
            store.replace_session(14, "coder", replace(coder.session, dispatch="ctx_takeover", account="cl1",
                                                       route="claude/claude-sonnet-5-5/medium"))
        reader = Tracking({REPO: TrackedProject(db)}, None)
        self.tracking.leases = reader.leases(REPO)
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

        code, output = self.invoke("review", SHA, dispatch="ctx_takeover")

        self.assertEqual(code, 0, output)
        self.assertEqual(self.tracking.lease("reviewer")["session"]["route"], "codex/gpt-6.2-sol/medium")
