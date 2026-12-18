from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fleet.loop.run import Loop, Project
from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountsStore
from fleet.tracking.api import Project as TrackedProject, Tracking
from tests.cli.test_review import BASE, CODER, REPO, SHA, CommandCase, lease_row
from tests.loop.run.support import MACHINE, FakeTracking, quiet_pull, row


SONNET = "claude/claude-sonnet-5-5/medium"
SOL_HEAD = "5" * 40


class ReviewerSeatTest(CommandCase):
    def test_starts_one_reviewer_on_the_next_model_of_the_tier(self):
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual((start["agent"], start["model"], start["effort"]), ("claude", "claude-sonnet-5-5", "medium"))
        self.assertEqual(start["title"], "#14 reviewer · claude-sonnet-5-5")
        self.assertEqual((start["run"], start["account"]), ("run_fleet", "cl1"))
        self.assertIn("fleet verdict PUSH|FIX", start["brief"])
        self.assertNotIn("same_model_fallback", start["brief"])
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

    def sessions(self, *entries):
        self.tracking.coder_sessions = [{"dispatch": f"ctx_{index}", "route": route, "started_at": float(index),
                                         "base": base} for index, (route, base) in enumerate(entries, 1)]

    def spare_antigravity(self):
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

    def test_reviewer_skips_only_the_model_of_the_session_that_authored_the_head(self):
        self.tracking.lease("coder")["session"]["route"] = SONNET
        self.sessions((CODER["route"], BASE), (SONNET, SOL_HEAD))
        self.tracking.ancestry = {SOL_HEAD: {SHA: False}}
        self.spare_antigravity()

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gpt-6.2-sol"])

    def pending_reroute(self):
        coder = self.tracking.lease("coder")
        coder["session"] |= {"route": SONNET, "account": ""}

    def test_reviewer_takes_the_free_target_of_a_pending_reroute(self):
        self.pending_reroute()

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])

    def test_reviewer_falls_back_to_the_model_still_coding_after_a_pending_reroute(self):
        self.pending_reroute()
        self.tracking.accounts[1]["available"] = False

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gpt-6.2-sol"])
        self.assertTrue(self.tracking.lease("reviewer")["same_model_fallback"])

    def test_reviewer_waits_when_no_recorded_session_can_be_shown_to_have_authored_the_head(self):
        cases = {
            "a session without its starting head": (((CODER["route"], None),), {}),
            "a later session without its starting head": (((CODER["route"], BASE), (SONNET, None)), {}),
            "git cannot compare": (((CODER["route"], BASE),), {BASE: {SHA: None}}),
        }
        for name, (entries, ancestry) in cases.items():
            with self.subTest(name):
                self.sessions(*entries)
                self.tracking.ancestry = ancestry

                code, output = self.invoke("review", SHA)

                self.assertEqual(code, 1, output)
                self.assertIn("can be shown to have authored", output)
                self.assertEqual(self.orca.starts, [])

    def test_a_first_session_coder_seats_a_reviewer_of_another_model(self):
        self.tracking.lease("coder")["coder_routes"] = [CODER["route"]]

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertNotEqual(self.orca.starts[0]["model"], "gpt-6.2-sol")

    def takeover(self, *, sol_authored):
        coder = self.tracking.lease("coder")
        coder["session"] |= {"route": SONNET, "account": "cl1"}
        coder["coder_routes"] = sorted([CODER["route"], SONNET]) + [SONNET]
        self.sessions((CODER["route"], BASE), (SONNET, SOL_HEAD))
        self.tracking.ancestry = {SOL_HEAD: {SHA: sol_authored}}

    def test_a_takeover_that_pushed_nothing_may_review_the_head_it_did_not_author(self):
        self.takeover(sol_authored=True)

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])
        self.assertEqual(self.tracking.authors["reviewer"], CODER["route"])

    def test_fallback_uses_the_recorded_head_author_after_a_takeover(self):
        self.takeover(sol_authored=True)
        self.tracking.accounts[1]["available"] = False

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gpt-6.2-sol"])
        self.assertTrue(self.tracking.lease("reviewer")["same_model_fallback"])

    def test_a_takeover_that_pushed_the_head_is_its_author(self):
        self.takeover(sol_authored=False)
        self.spare_antigravity()

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gpt-6.2-sol"])
        self.assertEqual(self.tracking.authors["reviewer"], SONNET)

    def test_a_takeover_within_the_same_second_as_the_commit_is_settled_by_ancestry(self):
        self.takeover(sol_authored=True)
        self.tracking.coder_sessions[0]["started_at"] = 100.0
        self.tracking.coder_sessions[1]["started_at"] = 200.25

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])

    def test_a_released_then_reopened_ticket_keeps_the_authorship_of_an_unchanged_head(self):
        self.tracking.leases = [lease_row("coder", CODER | {"dispatch": "ctx_opus", "terminal": "pane-opus",
                                                            "route": SONNET, "account": "cl1"})]
        self.sessions((CODER["route"], BASE), (SONNET, SHA))
        self.tracking.ancestry = {SHA: {SHA: True}}

        code, output = self.invoke("review", SHA, dispatch="ctx_opus", terminal="pane-opus")

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])

    def test_an_older_tracker_refuses_before_launching_a_reviewer(self):
        self.tracking.legacy = True

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 1, output)
        self.assertIn("does not record who authored", output)
        self.assertEqual(self.orca.starts, [])
        self.assertIsNone(self.tracking.lease("reviewer"))

    def test_an_older_tracker_refuses_a_reviewer_replacement_before_launch(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        reviewer = self.tracking.lease("reviewer")
        self.tracking.legacy = True

        with patch.object(self.orca, "call", side_effect=OrcaError("dispatch inactive", code="dispatch_inactive")):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 1, output)
        self.assertIn("does not record who authored", output)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertEqual(self.tracking.lease("reviewer")["session"], reviewer["session"])

    def test_a_green_ui_head_clears_without_authorship_or_a_lease_write_when_ui_review_is_off(self):
        self.tracking.body = "Kind: ui\nTier: normal"
        self.tracking.project["ui_review"] = False
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                self.tracking.legacy = legacy
                self.sessions((CODER["route"], None))

                code, output = self.invoke("review", SHA)

                self.assertEqual(code, 0, output)
                self.assertIn("UI ticket", output)
                self.assertEqual((self.orca.starts, self.tracking.writes), ([], []))

    def test_a_red_ui_head_still_fails(self):
        self.tracking.body = "Kind: ui\nTier: normal"
        self.tracking.runs[1]["conclusion"] = "failure"

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 1, output)
        self.assertNotIn("UI ticket", output)

    def test_a_replacement_moves_the_session_head_and_author_in_one_write(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        head = "c" * 40
        self.tracking.runs[2] = self.tracking.runs[1] | {"head_sha": head, "run_number": 2}
        self.tracking.lease("reviewer")["updated_at"] -= 16 * 60
        self.tracking.writes.clear()

        code, output = self.invoke("review", head)

        self.assertEqual(code, 0, output)
        actions = [write["action"] for write in self.tracking.writes]
        [replaced] = [write for write in self.tracking.writes if write["action"] == "replace"]
        self.assertNotIn("stage", actions)
        self.assertEqual((replaced["stage"], replaced["commit"], replaced["author_route"]),
                         ("Reviewing", head, CODER["route"]))
        self.assertEqual(self.tracking.lease("reviewer")["commit"], head)

    def test_a_reviewer_replacement_can_recover_a_lost_reply(self):
        for committed in (False, True):
            with self.subTest(committed=committed):
                if self.tracking.lease("reviewer") is None:
                    self.assertEqual(self.invoke("review", SHA)[0], 0)
                previous = self.tracking.lease("reviewer")
                previous["updated_at"] -= 1000
                count = previous["restarts"]
                starts = len(self.orca.starts)
                write = self.tracking.write

                def lose_reply(body):
                    if committed:
                        write(body)
                    raise ConnectionError("reply lost")

                with patch.object(self.tracking, "write", side_effect=lose_reply):
                    code, output = self.invoke("review", SHA)
                self.assertEqual(code, 1, output)
                self.assertIn("reply lost", output)
                code, output = self.invoke("review", SHA)
                self.assertEqual(code, 0, output)
                reviewer = self.tracking.lease("reviewer")
                self.assertEqual(reviewer["restarts"], count + 1)
                self.assertEqual(reviewer["commit"], SHA)
                self.assertEqual(len({row["request"] for row in self.orca.starts[starts:]}), 1)
                self.assertEqual(self.tracking.lease("coder")["spawned"].count(reviewer["session"]["dispatch"]), 1)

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
        self.sessions((CODER["route"], BASE), (SONNET, SOL_HEAD))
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

    def test_closed_terminal_keeps_its_lease_when_no_valid_seat_and_is_replaced_later(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        previous = self.orca.starts[0]["request"]
        self.tracking.accounts[1]["available"] = False
        self.tracking.accounts[0]["available"] = False

        def inspect(group, verb, *_args):
            if (group, verb) == ("orchestration", "worker-show"):
                return {"worker": {"state": "ready"}}
            if (group, verb) == ("terminal", "show"):
                return {"terminal": {"connected": False}}
            self.fail(f"Unexpected Orca call {(group, verb)}")

        with patch.object(self.orca, "call", inspect):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 75, output)
        self.assertIn("no free reviewer route", output)
        self.assertIn("quota exhausted", output)
        self.assertEqual(self.tracking.lease("reviewer")["session"]["dispatch"], "ctx_reviewer1")

        self.tracking.accounts[1]["available"] = True
        with patch.object(self.orca, "call", inspect):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.orca.starts[-1]["request"], previous)
        self.assertNotEqual(self.tracking.lease("reviewer")["session"]["dispatch"], "ctx_reviewer1")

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

    def test_loop_upgrades_v3_and_review_skips_the_model_of_the_recorded_head_author(self):
        from fleet.store import coder_sessions, record_session_base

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
            record_session_base(store, 14, CODER["dispatch"], BASE)
            record_session_base(store, 14, "ctx_takeover", SOL_HEAD)
            self.tracking.coder_sessions = coder_sessions(store, 14)
        self.tracking.ancestry = {SOL_HEAD: {SHA: False}}
        reader = Tracking({REPO: TrackedProject(db)}, None)
        self.tracking.leases = reader.leases(REPO)
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

        code, output = self.invoke("review", SHA, dispatch="ctx_takeover")

        self.assertEqual(code, 0, output)
        self.assertEqual(self.tracking.lease("reviewer")["session"]["route"], "codex/gpt-6.2-sol/medium")
