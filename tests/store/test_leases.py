import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from time import time
from unittest.mock import patch

from fleet.store import (AccountAgentMismatch, LeaseExists, LeaseNotFound, LeaseSession, SessionMismatch,
                         coder_sessions, forget_coder_sessions, head_author, open_project, record_session_base,
                         review_author, route_models, write_head_author)


class LeaseStoreTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "project.sqlite3"
        self.now = 1000
        self.store = self.enterContext(open_project(self.path, clock=lambda: self.now))
        self.session = LeaseSession("start", "pane-one", "host-one", "seat-one", "route-one", "normal")

    def add_lease(self, role="coder"):
        self.store.open_lease(42, role, repository="example/project", stage="coding", session=self.session)

    def test_session_writes_refuse_an_account_configured_for_a_different_agent(self):
        config = self.path.parent / "config.toml"
        config.write_text('[accounts.seat-one]\nagent = "codex"\nhosts = ["host-one"]\n', encoding="utf-8")
        self.enterContext(patch.dict("os.environ", {"FLEET_CONFIG_DIR": str(config.parent)}))
        self.session = replace(self.session, route="codex/model/medium")
        self.add_lease()
        lease, = self.store.list_leases()
        mismatch = replace(self.session, route="claude/model/medium")
        attempts = {
            "open": lambda: self.store.open_lease(43, "coder", repository="example/project", stage="coding",
                                                  session=mismatch),
            "replace": lambda: self.store.replace_session(42, "coder", mismatch),
            "restart": lambda: self.store.restart_session(lease, mismatch),
            "promote": lambda: self.store.promote_coder(42, replace(mismatch, tier="hard"), 1, "reason"),
        }
        for operation, write in attempts.items():
            with self.subTest(operation=operation), self.assertRaisesRegex(AccountAgentMismatch, "account.*route"):
                write()
        self.assertEqual(self.store.list_leases(), [lease])

    def test_reads_hide_a_legacy_mismatched_account(self):
        config = self.path.parent / "config.toml"
        self.enterContext(patch.dict("os.environ", {"FLEET_CONFIG_DIR": str(config.parent)}))
        self.session = replace(self.session, route="claude/model/medium")
        self.add_lease()
        config.write_text('[accounts.seat-one]\nagent = "codex"\nhosts = ["host-one"]\n', encoding="utf-8")
        with open_project(self.path) as reopened:
            lease, = reopened.list_leases()
        self.assertEqual(lease.session, replace(self.session, account=""))

    def test_open_persists_fields_and_allows_one_lease_per_role(self):
        self.add_lease()
        self.now = 1005
        with self.assertRaises(LeaseExists):
            self.add_lease()
        self.add_lease("reviewer")
        self.now = 1020

        with open_project(self.path, clock=lambda: self.now) as reopened:
            coder, reviewer = reopened.list_leases()

        self.assertEqual(
            (coder.repository, coder.issue, coder.role, coder.stage, coder.commit, coder.session),
            ("example/project", 42, "coder", "coding", None, self.session),
        )
        self.assertEqual(
            (coder.started_at, coder.updated_at, coder.prompted_at, coder.restarts, coder.age_seconds),
            (1000, 1000, None, 0, 20),
        )
        self.assertEqual((reviewer.role, reviewer.age_seconds), ("reviewer", 15))

    def test_a_version_one_database_gains_the_advisor_role_and_keeps_its_leases(self):
        from fleet.store.leases import CREATE_LEASES
        old = Path(self.enterContext(tempfile.TemporaryDirectory())) / "old.sqlite3"
        with open_project(old) as fresh:
            db = fresh._connection
            db.execute("DROP TABLE leases")
            db.execute(CREATE_LEASES.replace(", 'advisor'", ""))
            db.execute("INSERT INTO leases VALUES (7, 'coder', 'r', 'Coding', NULL, 'd', 't', 'h', 'a', 'x/y/z', 'hard', 0, 1, 1, NULL)")
            db.execute("PRAGMA user_version = 1")
            db.commit()
        with open_project(old) as store:
            store.open_lease(7, "advisor", repository="r", stage="Advising 1", session=self.session)
            self.assertEqual([lease.role for lease in store.list_leases()], ["advisor", "coder"])

    def test_coder_routes_survive_every_lease_transfer_and_release(self):
        self.session = replace(self.session, route="codex/first/medium")
        self.add_lease()
        rerouted = replace(self.session, route="claude/second/medium")
        self.store.replace_session(42, "coder", rerouted)
        coder, = self.store.list_leases()
        restarted = replace(rerouted, dispatch="restart", route="claude/third/medium")
        self.assertTrue(self.store.restart_session(coder, restarted))
        self.assertFalse(self.store.restart_session(coder, replace(restarted, route="claude/rejected/medium")))
        self.store.promote_coder(42, replace(restarted, route="codex/fourth/high", tier="hard"), 1, "reason")
        self.store.delete_lease(42, "coder")

        with open_project(self.path) as store:
            store.open_lease(42, "coder", repository="example/project", stage="coding",
                             session=replace(self.session, route="codex/fifth/high"))
            coder, = store.list_leases()
        self.assertEqual(coder.coder_routes[-1], "codex/fifth/high")
        self.assertCountEqual(coder.coder_routes[:-1], ["codex/first/medium", "claude/second/medium",
                                                  "claude/third/medium", "codex/fourth/high", "codex/fifth/high"])

    def test_a_route_change_without_a_new_session_keeps_the_confirmed_coder_route(self):
        self.session = replace(self.session, route="codex/first/medium")
        self.add_lease()
        self.store.replace_session(42, "coder", replace(self.session, route="claude/second/medium"))
        pending, = self.store.list_leases()
        self.store.replace_session(42, "coder", replace(pending.session, dispatch="restart"))
        restarted, = self.store.list_leases()
        self.store.replace_session(42, "coder", replace(restarted.session, route="codex/first/medium"))
        pending_back, = self.store.list_leases()
        self.store.delete_lease(42, "coder")
        self.store.open_lease(42, "coder", repository="example/project", stage="coding",
                              session=replace(self.session, route="codex/third/high"))
        reopened, = self.store.list_leases()

        self.assertEqual(pending.session.route, "claude/second/medium")
        self.assertEqual(pending.coder_routes[-1], "codex/first/medium")
        self.assertEqual(pending.latest_coder_models, {"first"})
        self.assertEqual(restarted.coder_routes[-1], "claude/second/medium")
        self.assertEqual(restarted.latest_coder_models, {"second"})
        self.assertEqual(pending_back.latest_coder_models, {"second"})
        self.assertEqual(reopened.coder_routes[-1], "codex/third/high")
        self.assertEqual(reopened.latest_coder_models, {"third"})

    def test_each_coder_session_is_recorded_with_its_starting_head_once(self):
        self.session = replace(self.session, route="codex/sol/medium")
        before = time()
        self.add_lease()
        self.store.replace_session(42, "coder", replace(self.session, dispatch="takeover", route="claude/opus/medium"))
        recorded = (record_session_base(self.store, 42, self.session.dispatch, "1" * 40),
                    record_session_base(self.store, 42, "takeover", "2" * 40),
                    record_session_base(self.store, 42, "takeover", "3" * 40),
                    record_session_base(self.store, 42, "missing", "4" * 40),
                    record_session_base(self.store, 42, "takeover", "not-a-commit"))
        sessions = coder_sessions(self.store, 42)

        self.assertEqual(recorded, (True, True, False, False, False))
        self.assertEqual([(entry["route"], entry["base"]) for entry in sessions],
                         [("codex/sol/medium", "1" * 40), ("claude/opus/medium", "2" * 40)])
        self.assertTrue(all(before - 1 <= entry["started_at"] <= time() + 1 for entry in sessions), sessions)

    def test_the_head_author_is_the_latest_session_whose_starting_head_does_not_contain_it(self):
        sessions = [{"route": "codex/sol/medium", "started_at": 100.0, "base": "1" * 40},
                    {"route": "claude/opus/medium", "started_at": 200.25, "base": "2" * 40}]
        sol_head, opus_head = "a" * 40, "b" * 40
        ancestry = {("1" * 40, sol_head): False, ("2" * 40, sol_head): True,
                    ("1" * 40, opus_head): False, ("2" * 40, opus_head): False}

        def author(head, overrides=None):
            known = ancestry | (overrides or {})
            return head_author(sessions, lambda base: known.get((base, head)))

        self.assertEqual(author(sol_head), "codex/sol/medium")
        self.assertEqual(author(opus_head), "claude/opus/medium")
        self.assertIsNone(author(sol_head, {("1" * 40, sol_head): True}))
        self.assertIsNone(author(sol_head, {("2" * 40, sol_head): None}))
        self.assertIsNone(head_author([sessions[0], sessions[1] | {"base": None}], lambda base: False))
        self.assertIsNone(head_author([], lambda base: False))

    def test_the_head_author_waits_on_evidence_that_does_not_line_up(self):
        sessions = [{"route": "codex/sol/medium", "started_at": 100.0, "base": "1" * 40},
                    {"route": "claude/opus/medium", "started_at": 200.0, "base": "2" * 40}]

        self.assertIsNone(head_author(sessions, {"1" * 40: True, "2" * 40: False}.get))
        self.assertIsNone(head_author(sessions, {"1" * 40: None, "2" * 40: False}.get))
        self.assertIsNone(head_author(sessions + [sessions[0] | {"base": "3" * 40}],
                                      {"1" * 40: False, "2" * 40: True, "3" * 40: False}.get))

    def test_sessions_that_started_in_the_same_instant_keep_their_recorded_order(self):
        self.session = replace(self.session, route="codex/sol/medium")
        self.add_lease()
        self.store.replace_session(42, "coder", replace(self.session, dispatch="takeover", route="claude/opus/medium"))
        record_session_base(self.store, 42, self.session.dispatch, "1" * 40)
        record_session_base(self.store, 42, "takeover", "2" * 40)
        with self.store._connection as connection:
            connection.execute("UPDATE coder_sessions SET started_at = 1000")
        sessions = coder_sessions(self.store, 42)

        self.assertEqual([entry["route"] for entry in sessions], ["codex/sol/medium", "claude/opus/medium"])
        self.assertEqual(head_author(sessions, lambda base: False), "claude/opus/medium")

    def test_a_pending_reroute_adds_no_coder_session(self):
        self.session = replace(self.session, route="codex/sol/medium")
        self.add_lease()
        self.store.replace_session(42, "coder", replace(self.session, route="codex/spark/medium"))
        pending = [entry["route"] for entry in coder_sessions(self.store, 42)]
        self.store.replace_session(42, "coder", replace(self.session, dispatch="restart", route="codex/spark/medium"))

        self.assertEqual(pending, ["codex/sol/medium"])
        self.assertEqual([entry["route"] for entry in coder_sessions(self.store, 42)],
                         ["codex/sol/medium", "codex/spark/medium"])

    def test_coder_sessions_survive_a_released_lease_and_a_reopen(self):
        self.session = replace(self.session, route="codex/sol/medium")
        self.add_lease()
        record_session_base(self.store, 42, self.session.dispatch, "1" * 40)
        self.store.delete_lease(42, "coder")
        released = coder_sessions(self.store, 42)
        self.store.open_lease(42, "coder", repository="example/project", stage="Coding",
                              session=replace(self.session, dispatch="reopened", route="claude/opus/medium"))
        forget_coder_sessions(self.store, [42])
        held = [entry["dispatch"] for entry in coder_sessions(self.store, 42)]
        self.store.delete_lease(42, "coder")
        forget_coder_sessions(self.store, [42])

        self.assertEqual([(entry["dispatch"], entry["base"]) for entry in released], [(self.session.dispatch, "1" * 40)])
        self.assertEqual(held, [self.session.dispatch, "reopened"])
        self.assertEqual(coder_sessions(self.store, 42), [])

    def test_a_database_from_the_first_sessions_table_gains_the_starting_head_column(self):
        self.add_lease()
        with self.store._connection as old:
            old.execute("DROP TABLE coder_sessions")
            old.execute("""CREATE TABLE coder_sessions (issue INTEGER NOT NULL, dispatch TEXT NOT NULL,
                           route TEXT NOT NULL, started_at REAL NOT NULL, PRIMARY KEY (issue, dispatch))""")
            old.execute("INSERT INTO coder_sessions VALUES (42, ?, ?, 1000)", (self.session.dispatch, self.session.route))

        with open_project(self.path, clock=lambda: self.now) as store:
            sessions = coder_sessions(store, 42)

        self.assertEqual([entry["base"] for entry in sessions], [None])

    def test_a_reviewer_lease_keeps_the_author_of_each_head_until_it_is_released(self):
        self.store.open_lease(42, "reviewer", repository="example/project", stage="Reviewing", session=self.session,
                              commit="a" * 40)
        with self.store._connection:
            write_head_author(self.store, 42, "a" * 40, "codex/sol/medium")
            write_head_author(self.store, 42, "c" * 40, "claude/opus/medium")
        kept = (review_author(self.store, 42, "a" * 40), review_author(self.store, 42, "c" * 40))
        self.store.delete_lease(42, "reviewer")

        self.assertEqual(kept, ("codex/sol/medium", "claude/opus/medium"))
        self.assertIsNone(review_author(self.store, 42, "c" * 40))

    def test_only_an_agent_model_effort_route_names_a_model(self):
        self.assertEqual(route_models("codex/sol/medium"), {"sol"})
        self.assertEqual(route_models("antigravity/gemini/-"), {"gemini"})
        for route in ("coder-route", "codex/sol", "codex/sol/medium/extra", "codex//medium", None, ""):
            with self.subTest(route=route):
                self.assertIsNone(route_models(route))

    def test_a_reroute_pending_at_the_upgrade_stays_unknown_until_a_session_takes_the_lease(self):
        self.session = replace(self.session, route="codex/sol/medium")
        self.add_lease()
        with self.store._connection as old:
            for trigger in ("record_first_coder_route", "record_next_coder_route", "confirm_first_coder_route",
                            "confirm_next_coder_route", "release_confirmed_coder_route"):
                old.execute(f"DROP TRIGGER {trigger}")
            old.execute("DROP TABLE coder_routes")
            old.execute("DROP TABLE confirmed_coder_routes")
            old.execute("PRAGMA user_version = 3")
        self.store.replace_session(42, "coder", replace(self.session, account="", route="claude/opus/medium"))

        with open_project(self.path) as store:
            pending, = store.list_leases()
            store.restart_session(pending, replace(pending.session, dispatch="restart"))
            restarted, = store.list_leases()

        self.assertEqual(pending.coder_routes, ["claude/opus/medium"])
        self.assertIsNone(pending.latest_coder_models)
        self.assertEqual(restarted.latest_coder_models, {"opus"})

    def test_a_started_coder_from_before_the_upgrade_is_confirmed_on_its_own_route(self):
        self.session = replace(self.session, route="codex/sol/medium")
        self.add_lease()
        with self.store._connection as old:
            for trigger in ("record_first_coder_route", "record_next_coder_route", "confirm_first_coder_route",
                            "confirm_next_coder_route", "release_confirmed_coder_route"):
                old.execute(f"DROP TRIGGER {trigger}")
            old.execute("DROP TABLE coder_routes")
            old.execute("DROP TABLE confirmed_coder_routes")
            old.execute("PRAGMA user_version = 3")

        with open_project(self.path) as store:
            started, = store.list_leases()
            store.replace_session(42, "coder", replace(started.session, account="", route="claude/opus/medium"))
            pending, = store.list_leases()

        self.assertEqual(started.coder_routes, ["codex/sol/medium", "codex/sol/medium"])
        self.assertEqual(started.latest_coder_models, {"sol"})
        self.assertEqual(pending.latest_coder_models, {"sol"})

    def test_a_legacy_reroute_that_kept_the_old_agents_account_stays_unknown_after_the_upgrade(self):
        config = self.path.parent / "config.toml"
        config.write_text('[accounts.seat-one]\nagent = "codex"\nhosts = ["host-one"]\n', encoding="utf-8")
        self.enterContext(patch.dict("os.environ", {"FLEET_CONFIG_DIR": str(config.parent)}))
        self.session = replace(self.session, route="codex/sol/medium")
        self.add_lease()
        with self.store._connection as old:
            for trigger in ("record_first_coder_route", "record_next_coder_route", "confirm_first_coder_route",
                            "confirm_next_coder_route", "release_confirmed_coder_route"):
                old.execute(f"DROP TRIGGER {trigger}")
            old.execute("DROP TABLE coder_routes")
            old.execute("DROP TABLE confirmed_coder_routes")
            old.execute("UPDATE leases SET route = 'claude/opus/medium' WHERE issue = 42")
            old.execute("PRAGMA user_version = 3")

        with open_project(self.path) as store:
            pending, = store.list_leases()

        self.assertEqual(pending.coder_routes, ["claude/opus/medium"])
        self.assertIsNone(pending.latest_coder_models)

    def test_a_coder_lease_keeps_legacy_fields_and_reports_no_fallback(self):
        self.add_lease()
        self.store.replace_session(42, "coder", replace(self.session, dispatch="restart"))
        coder, = self.store.list_leases()

        self.assertEqual(set(asdict(coder)), {
            "issue", "role", "repository", "stage", "commit", "session", "restarts", "started_at", "updated_at",
            "prompted_at", "age_seconds", "spawned", "escalations", "escalation_reason", "escalated_at",
            "tier_started_at", "coder_routes", "harness", "same_model_fallback", "wake"})
        self.assertIsNone(coder.wake)
        self.assertIsNone(coder.harness)
        self.assertFalse(coder.same_model_fallback)

    def test_heartbeat_refreshes_its_own_lease_and_clears_prompt(self):
        self.add_lease()
        self.add_lease("reviewer")
        self.now = 1600
        self.store.mark_prompted(42, "coder")
        self.now = 1610
        self.store.mark_prompted(42, "coder")
        self.assertEqual(self.store.list_leases()[0].prompted_at, 1600)

        self.store.update_lease(42, "coder", dispatch="start", terminal="pane-one")
        self.now = 1615
        coder, reviewer = self.store.list_leases()
        self.assertEqual((coder.started_at, coder.updated_at, coder.prompted_at, coder.age_seconds),
                         (1000, 1610, None, 5))
        self.assertEqual(reviewer.updated_at, 1000)

    def test_stage_prompt_restarts_and_replacement_preserve_times(self):
        self.add_lease()
        self.now = 1600
        self.store.mark_prompted(42, "coder")
        self.now = 1900
        replacement = LeaseSession("next", "pane-two", "host-two", "seat-two", "route-two", "hard")
        self.store.replace_session(42, "coder", replacement)
        self.store.set_stage(42, "coder", "reviewing", "reviewed-head")
        self.store.raise_restarts(42, "coder", previously=0)
        self.store.raise_restarts(42, "coder", previously=0)
        self.store.raise_restarts(42, "coder", previously=1)

        with self.assertRaises(SessionMismatch):
            self.store.update_lease(42, "coder", dispatch="start", terminal="pane-one")
        with self.assertRaises(SessionMismatch):
            self.store.update_lease(42, "coder", dispatch="next", terminal="pane-one")

        lease, = self.store.list_leases()
        self.assertEqual((lease.session, lease.stage, lease.commit, lease.restarts),
                         (replacement, "reviewing", "reviewed-head", 2))
        self.assertEqual((lease.started_at, lease.updated_at, lease.prompted_at, lease.age_seconds),
                         (1000, 1000, 1600, 900))

        self.store.update_lease(42, "coder", dispatch="next", terminal="pane-two")
        self.assertEqual(self.store.list_leases()[0].updated_at, 1900)

    def test_delete_is_repeatable_and_leaves_the_other_role(self):
        self.add_lease()
        self.add_lease("reviewer")
        self.store.delete_lease(42, "coder")
        self.store.delete_lease(42, "coder")

        reviewer, = self.store.list_leases()
        self.assertEqual(reviewer.role, "reviewer")
        with self.assertRaises(LeaseNotFound):
            self.store.update_lease(42, "coder", dispatch="start", terminal="pane-one")

    def test_spawned_reviewers_follow_the_coder_lease_and_are_marked_done_on_release(self):
        self.add_lease()
        reviewer = LeaseSession("review", "review-pane", "host-two", "seat-two", "route-two", "normal")
        self.store.open_lease(42, "reviewer", repository="example/project", stage="Reviewing", session=reviewer,
                              spawned_by={"dispatch": "start", "terminal": "pane-one"})
        coder, _ = self.store.list_leases()
        self.assertEqual(coder.spawned, [
            {"dispatch": "review", "terminal": "review-pane", "host": "host-two", "done": False},
        ])

        successor = LeaseSession("successor", "next-pane", "host-one", "seat-one", "route-one", "normal")
        self.store.replace_session(42, "coder", successor)
        self.store.delete_lease(42, "reviewer")
        with open_project(self.path) as reopened:
            coder, = reopened.list_leases()
        self.assertEqual(coder.session, successor)
        self.assertEqual(coder.spawned, [
            {"dispatch": "review", "terminal": "review-pane", "host": "host-two", "done": True},
            {"dispatch": "start", "terminal": "pane-one", "host": "host-one", "done": True},
        ])
