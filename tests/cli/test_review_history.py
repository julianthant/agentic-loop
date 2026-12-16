import io
import json
from contextlib import redirect_stderr
from hashlib import sha256
from pathlib import Path
from time import time
from unittest.mock import patch

from fleet.cli import main
from fleet.github.checkout import git
from fleet.store import LeaseSession, coder_sessions, open_project
from tests.cli.controls_support import OPUS, REPO, ControlsCase
from tests.cli.test_review import CODER, SHA, CommandCase

TIER_ROUTE = CODER["route"]
IDENTITY = {"GIT_AUTHOR_NAME": "Fleet Tests", "GIT_AUTHOR_EMAIL": "fleet@localhost",
            "GIT_COMMITTER_NAME": "Fleet Tests", "GIT_COMMITTER_EMAIL": "fleet@localhost"}


class ReviewHistoryCase(ControlsCase):
    def setUp(self):
        super().setUp()
        self.origin = int(time()) - 100_000
        self.work = self.root.parent.resolve() / "work"
        self.run_git(self.root, 0, "init", "-b", "main")
        self.base = self.commit(self.root, 10, "base")
        self.run_git(self.root, 50, "worktree", "add", "-b", "task/a", str(self.work))
        self.first = self.commit(self.work, 200, "first")
        self.second = self.commit(self.work, 400, "second")
        self.head = self.commit(self.work, 600, "third")
        self.session("one", TIER_ROUTE, 100, self.base, exited=320)
        self.session("two", OPUS, 300, None, exited=480)
        self.session("three", TIER_ROUTE, 500, self.second, exited=700)
        with open_project(self.database) as store, store._connection as connection:
            store.set_operator_digest(sha256(b"private").hexdigest())
            connection.execute(
                "INSERT INTO tickets (repository, issue, state, branch, worktree, ci_rounds, fix_rounds, tier, updated_at, "
                "host, dispatch, terminal, blocked) VALUES (?, 7, 'coding', 'task/a', ?, 2, 1, 'normal', ?, 'mac', "
                "'ctx_three', 'pane-three', 'Waiting on: review')", (REPO, str(self.work), self.origin + 700.0))
        self.enterContext(patch.dict("os.environ", {
            "FLEET_OPERATOR_TOKEN": "private", "FLEET_ROLE": "", "FLEET_ISSUE": "", "FLEET_DISPATCH_ID": ""}))
        self.remote = self.enterContext(patch("fleet.cli.review_history.fresh_head", return_value=self.head))

    def run_git(self, path, at, *args):
        stamp = f"{self.origin + at} +0000"
        code, output = git(path, *args, git_env=IDENTITY | {"GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp})
        self.assertEqual(code, 0, output)
        return output

    def commit(self, path, at, message):
        self.run_git(path, at, "commit", "--allow-empty", "-m", message)
        return self.run_git(path, at, "rev-parse", "HEAD")

    def accounts_sql(self, statement, *values):
        self.accounts.reservations(lambda connection: connection.execute(statement, values))

    def project_sql(self, statement, *values):
        with open_project(self.database) as store, store._connection as connection:
            connection.execute(statement, values)

    def session(self, name, route, at, base, *, exited, worktree=None, issue=7, listed=True,
                role="coder"):
        reserved, dispatch, request = self.origin + at + 0.5, f"ctx_{name}", f"worker_start:{name}"
        slot = json.dumps((str(self.database.resolve()), issue, role))
        self.accounts_sql(
            "INSERT INTO seat_reservations (request, agent, account, route, slot, dispatch, reserved_at, settled_at, host, "
            "terminal, worktree) VALUES (?, ?, '', ?, ?, ?, ?, ?, 'mac', ?, ?)",
            request, route.split("/")[0], route, slot, dispatch, reserved, reserved + 20, f"pane-{name}",
            str(worktree or self.work))
        self.accounts.record_check(request, {"checked_at": reserved + 1, "run": "run_fleet", "host": "mac",
                                             "route": route, "base": base, "prepare_base": False})
        if exited:
            self.accounts_sql("INSERT INTO worker_exits VALUES (?, 'mac', ?, ?)", dispatch, f"pane-{name}",
                              float(self.origin + exited))
        if listed:
            self.project_sql("INSERT INTO coder_sessions VALUES (?, ?, ?, ?, ?)", issue, dispatch, route, reserved + 10, base)
            self.project_sql("INSERT OR REPLACE INTO outcome_sessions VALUES (?, ?, ?, 'normal', ?)", issue, dispatch, route,
                             reserved + 10)

    def inspect(self, commit=None):
        return self.fleet("review-history", "inspect", "7", commit or self.head)

    def repair(self, proof, commit=None):
        return self.fleet("review-history", "repair", "7", commit or self.head, "--expect", proof)

    def proof(self):
        code, output, error = self.inspect()
        self.assertEqual(code, 0, error)
        return json.loads(output)["proof"]

    def sessions(self):
        with open_project(self.database) as store:
            return coder_sessions(store, 7)

    def bases(self):
        return [row["base"] for row in self.sessions()]

    def dump(self):
        with open_project(self.database) as store:
            return [line for line in store._connection.iterdump()
                    if "base_recoveries" not in line and 'INSERT INTO "coder_sessions"' not in line]

    def assert_refused(self, reason):
        code, output, error = self.inspect()
        self.assertEqual(code, 1, output)
        self.assertIn(reason, error)
        for private in ("ctx_", "pane-", str(self.work), TIER_ROUTE, OPUS):
            self.assertNotIn(private, error)
        self.assertEqual(self.bases(), [self.base, None, self.second])

    def rewrite(self, name, change):
        code, where = git(self.work, "rev-parse", "--path-format=absolute", "--git-path", f"logs/{name}")
        self.assertEqual(code, 0)
        log = Path(where)
        saved = log.read_text(encoding="utf-8")
        log.write_text("".join(change(saved.splitlines(keepends=True))), encoding="utf-8")
        return lambda: log.write_text(saved, encoding="utf-8")

    def assert_repair_refused(self, proof, reason):
        self.assertIn(reason, self.repair(proof)[2])
        with open_project(self.database) as store:
            self.assertEqual(store._connection.execute("SELECT count(*) FROM base_recoveries").fetchone()[0], 0)
        self.assertEqual(self.bases(), [self.base, None, self.second])


class ReviewHistoryTest(ReviewHistoryCase):
    def test_inspection_proves_the_missing_start_and_writes_nothing(self):
        before = self.dump()

        code, output, error = self.inspect()

        self.assertEqual(code, 0, error)
        found = json.loads(output)
        self.assertEqual({key: found[key] for key in ("issue", "commit", "sessions", "starting_commits")},
                         {"issue": 7, "commit": self.head, "sessions": 3, "starting_commits": {"2": self.first}})
        self.assertNotIn("ctx_", output)
        self.assertEqual((self.bases(), self.dump()), ([self.base, None, self.second], before))

    def test_repair_fills_only_the_proven_start_and_repeats_safely(self):
        proof, before = self.proof(), self.dump()

        code, output, error = self.repair(proof)
        self.assertEqual(code, 0, error)
        self.assertTrue(json.loads(output)["changed"])
        self.assertEqual((self.bases(), self.dump()), ([self.base, self.first, self.second], before))

        code, output, error = self.repair(proof)
        self.assertEqual(code, 0, error)
        self.assertFalse(json.loads(output)["changed"])
        with open_project(self.database) as store:
            [receipt] = store._connection.execute('SELECT issue, dispatch, base, "commit", proof FROM base_recoveries')
        self.assertEqual(tuple(receipt), (7, "ctx_two", self.first, self.head, proof))

    def test_repair_needs_the_operator_and_the_exact_inspected_proof(self):
        proof = self.proof()
        for env in ({"FLEET_OPERATOR_TOKEN": ""}, {"FLEET_OPERATOR_TOKEN": "wrong"}, {"FLEET_API_TOKEN": "private"},
                    {"FLEET_ROLE": "coder"}, {"ORCA_AGENT_LAUNCH_TOKEN": "worker"}):
            with self.subTest(keys=list(env)), patch.dict("os.environ", env):
                self.assertEqual(self.repair(proof)[0], 1)
        self.assertIn("changed since the inspection", self.repair("0" * 64)[2])
        self.assertEqual(self.bases(), [self.base, None, self.second])

    def test_repair_stops_when_a_worker_or_commit_arrives_after_the_inspection(self):
        proof = self.proof()
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession("ctx_four", "pane-four", "mac", "", OPUS, "normal"))
        self.assertIn("lease", self.repair(proof)[2])
        self.project_sql("DELETE FROM leases")
        self.project_sql("DELETE FROM coder_sessions WHERE dispatch = 'ctx_four'")
        self.commit(self.work, 800, "late")
        self.assertIn("not the clean head", self.repair(proof)[2])
        self.assertEqual(self.bases(), [self.base, None, self.second])

    def test_a_captured_start_must_agree_with_the_worktree_history(self):
        self.accounts.record_check("worker_start:two", {"checked_at": time(), "host": "mac", "route": OPUS,
                                                        "base": self.second, "prepare_base": False})
        self.assert_refused("coder session 2 of 3 has conflicting starting commits")

    def test_refuses_unproven_launches(self):
        cases = {
            "no launch record": ("DELETE FROM seat_reservations WHERE dispatch = 'ctx_two'", "has no single launch record"),
            "another worktree": ("UPDATE seat_reservations SET worktree = '/elsewhere' WHERE dispatch = 'ctx_two'",
                                 "ran on another host, worktree or route"),
            "another host": ("UPDATE seat_reservations SET host = 'pc' WHERE dispatch = 'ctx_two'",
                             "ran on another host, worktree or route"),
            "unconfirmed exit": ("DELETE FROM worker_exits WHERE dispatch = 'ctx_one'",
                                 "a worker has no confirmed exit"),
            "exit after the next commit": ("UPDATE worker_exits SET exited_at = exited_at + 100 WHERE dispatch = 'ctx_one'",
                                           "the branch moved while coder session 2 of 3 was starting"),
            "uncertain launch": ("UPDATE seat_reservations SET uncertain = 'stop' WHERE dispatch = 'ctx_three'",
                                 "a worker start is pending or uncertain"),
        }
        for name, (statement, reason) in cases.items():
            with self.subTest(name):
                saved = [tuple(row) for row in self.accounts.reservations(
                    lambda connection: connection.execute("SELECT * FROM seat_reservations").fetchall())]
                exits = [tuple(row) for row in self.accounts.reservations(
                    lambda connection: connection.execute("SELECT * FROM worker_exits").fetchall())]
                self.accounts_sql(statement)
                self.assert_refused(reason)
                for table, rows in (("seat_reservations", saved), ("worker_exits", exits)):
                    self.accounts_sql(f"DELETE FROM {table}")
                    for row in rows:
                        self.accounts_sql(f"INSERT INTO {table} VALUES ({', '.join('?' * len(row))})", *row)
        self.proof()

    def test_an_unlisted_worker_in_the_gap_needs_its_own_exit(self):
        self.session("extra", OPUS, 250, None, exited=None, listed=False)
        self.assert_refused("a worker has no confirmed exit")

    def test_every_possible_writer_needs_a_confirmed_exit(self):
        for name, at in (("early", 20), ("middle", 350)):
            with self.subTest(name):
                self.session(name, OPUS, at, None, exited=None, listed=False)
                self.assert_refused("a worker has no confirmed exit")
                self.accounts_sql("DELETE FROM seat_reservations WHERE dispatch = ?", f"ctx_{name}")
        self.accounts_sql("DELETE FROM worker_exits WHERE dispatch = 'ctx_three'")
        self.assert_refused("a worker has no confirmed exit")

    def test_an_unlisted_worker_may_not_overlap_a_commit(self):
        self.session("middle", OPUS, 350, None, exited=450, listed=False)
        self.assert_refused("the branch moved while an unrecorded worker was running")
        self.accounts_sql("UPDATE worker_exits SET exited_at = ? WHERE dispatch = 'ctx_middle'", self.origin + 380.0)
        self.proof()

    def test_an_earlier_worker_may_not_outlive_a_known_start_across_a_commit(self):
        self.accounts_sql("UPDATE worker_exits SET exited_at = ? WHERE dispatch = 'ctx_two'", self.origin + 650.0)
        self.assert_refused("the branch moved while a worker from before coder session 3 of 3 was running")

    def test_a_worker_arriving_after_the_inspection_stops_the_repair(self):
        proof = self.proof()
        self.session("late", OPUS, 750, None, exited=None, listed=False)
        self.assertIn("a worker has no confirmed exit", self.repair(proof)[2])
        self.assertEqual(self.bases(), [self.base, None, self.second])

    def test_losing_decisive_evidence_invalidates_the_proof(self):
        start = {"host": "mac", "route": OPUS, "run": "run_fleet", "prepare_base": False}
        self.accounts.record_check("worker_start:two", start | {"checked_at": time(), "base": self.first})
        proof = self.proof()
        self.accounts.record_check("worker_start:two", start | {"checked_at": time() + 1, "base": None})
        self.assertIn("changed since the inspection", self.repair(proof)[2])
        proof = self.proof()
        self.accounts_sql("UPDATE worker_exits SET exited_at = exited_at + 1 WHERE dispatch = 'ctx_three'")
        self.assertIn("changed since the inspection", self.repair(proof)[2])
        self.assertEqual(self.bases(), [self.base, None, self.second])

    def test_a_head_made_outside_its_authors_run_is_refused(self):
        proof = self.proof()
        for exited, reason in ((550, "the branch moved while no recorded session was running"),
                               (600, "cannot be placed inside one session's run")):
            with self.subTest(exited=exited):
                self.accounts_sql("UPDATE worker_exits SET exited_at = ? WHERE dispatch = 'ctx_three'",
                                  float(self.origin + exited))
                self.assert_refused(reason)
                self.assert_repair_refused(proof, reason)

    def test_a_head_the_branch_reached_twice_is_refused(self):
        self.run_git(self.work, 620, "reset", "--hard", self.second)
        self.run_git(self.work, 640, "reset", "--hard", self.head)
        self.assert_refused("cannot be placed inside one session's run")

    def test_a_reviewer_in_the_worktree_counts_as_a_possible_writer(self):
        proof = self.proof()
        self.session("reader", OPUS, 350, None, exited=None, listed=False, role="reviewer")
        self.assert_refused("a worker has no confirmed exit")
        self.assert_repair_refused(proof, "a worker has no confirmed exit")
        self.accounts_sql("INSERT INTO worker_exits VALUES ('ctx_reader', 'mac', 'pane-reader', ?)", self.origin + 450.0)
        self.assert_refused("the branch moved while an unrecorded worker was running")
        self.accounts_sql("UPDATE worker_exits SET exited_at = ? WHERE dispatch = 'ctx_reader'", self.origin + 380.0)
        self.assert_repair_refused(proof, "changed since the inspection")
        self.accounts_sql("UPDATE seat_reservations SET worktree = '/elsewhere' WHERE dispatch = 'ctx_reader'")
        self.assertEqual(self.proof(), proof)

    def test_contradictory_or_unfinished_launch_custody_is_refused(self):
        start = {"host": "mac", "route": OPUS, "run": "run_fleet", "base": None}
        proof = self.proof()
        self.accounts.record_check("worker_start:two", start | {"checked_at": time(), "prepare_base": True})
        self.assert_refused("coder session 2 of 3 has an unfinished launch record")
        self.assert_repair_refused(proof, "unfinished launch record")

        self.accounts.record_check("worker_start:two", start | {
            "checked_at": time() + 1, "prepare_base": False, "execution_host": "host-a"})
        self.accounts_sql("UPDATE seat_reservations SET execution_host = 'host-a' WHERE dispatch = 'ctx_two'")
        proof = self.proof()
        self.accounts_sql("UPDATE seat_reservations SET execution_host = 'host-b' WHERE dispatch = 'ctx_two'")
        self.assert_refused("conflicting execution hosts")
        self.assert_repair_refused(proof, "conflicting execution hosts")
        self.accounts_sql("UPDATE seat_reservations SET execution_host = 'host-a', pane = 'moved' WHERE dispatch = 'ctx_two'")
        self.assert_repair_refused(proof, "changed since the inspection")
        self.accounts_sql("UPDATE seat_reservations SET execution_host = 'host-b' WHERE dispatch = 'ctx_one'")
        self.assert_refused("conflicting execution hosts")

    def test_a_recreated_branch_does_not_cover_the_first_session(self):
        def recreated(at):
            return lambda lines: [f"{'0' * 40} {self.first} Fleet Tests <fleet@localhost> {self.origin + at} +0000\t"
                                  "branch: Created from HEAD\n", *lines[2:]]

        for at in (250, 310):
            with self.subTest(at=at):
                restore = self.rewrite("refs/heads/task/a", recreated(at))
                self.assert_refused("the branch history does not cover coder session 1 of 3")
                restore()

    def test_inspection_creates_no_directories(self):
        self.proof()
        self.assertFalse((self.root / "roadmap" / "tickets").exists())
        empty, config = self.root.parent / "empty", self.root.parent / "absent"
        empty.mkdir()
        for name in ("fleet.toml", ".gitignore"):
            (empty / name).write_text((self.root / name).read_text(encoding="utf-8"), encoding="utf-8")
        for settings in (config, self.config):
            with self.subTest(settings.name), patch.dict("os.environ", {"FLEET_CONFIG_DIR": str(settings)}), \
                    redirect_stderr(io.StringIO()) as error:
                self.assertEqual(main(["review-history", "inspect", "7", self.head, "--project", str(empty)]), 1)
                self.assertIn("no saved Fleet records", error.getvalue())
        self.assertEqual((sorted(path.name for path in empty.iterdir()), config.exists()),
                         ([".gitignore", "fleet.toml"], False))

    def test_another_ticket_in_the_worktree_is_branch_reuse(self):
        self.session("other", OPUS, 20, None, exited=30, issue=8, listed=False)
        self.assert_refused("another ticket used this worktree")

    def test_the_first_session_cannot_be_recovered(self):
        self.project_sql("UPDATE coder_sessions SET base = NULL WHERE dispatch = 'ctx_one'")
        code, _, error = self.inspect()
        self.assertEqual(code, 1)
        self.assertIn("coder session 1 of 3 has no earlier known start", error)

    def test_refuses_missing_discontinuous_or_conflicting_worktree_history(self):
        branch = "refs/heads/task/a"
        cases = (
            ("HEAD", lambda lines: [], "worktree history is missing or discontinuous"),
            ("HEAD", lambda lines: [line for line in lines if self.first not in line[41:81]],
             "worktree history is missing or discontinuous"),
            (branch, lambda lines: lines[1:], "branch history is missing or discontinuous"),
            (branch, lambda lines: [line.replace(str(self.origin + 400), str(self.origin + 150)) for line in lines],
             "branch history is missing or discontinuous"),
            (branch, lambda lines: [line.replace(str(self.origin + 200), str(self.origin + 310)) for line in lines],
             "the branch moved while coder session 2 of 3 was starting"),
        )
        for name, change, reason in cases:
            with self.subTest(name=name, reason=reason):
                restore = self.rewrite(name, change)
                self.assert_refused(reason)
                restore()
        self.proof()

    def test_a_branch_switch_after_the_first_session_is_refused(self):
        self.run_git(self.work, 800, "checkout", "--detach")
        self.run_git(self.work, 810, "checkout", "task/a")
        self.assert_refused("the worktree switched branches")

    def test_a_known_start_that_disagrees_with_the_history_refuses_the_ticket(self):
        self.project_sql("UPDATE coder_sessions SET base = ? WHERE dispatch = 'ctx_three'", self.first)
        code, _, error = self.inspect()
        self.assertEqual(code, 1)
        self.assertIn("coder session 3 of 3 has conflicting starting commits", error)

    def test_a_stale_dirty_or_unpushed_head_is_refused(self):
        self.assertIn("not the pushed head", self.inspect(self.second)[2])
        (self.work / "left-over").write_text("draft", encoding="utf-8")
        self.assert_refused("not the clean head")
        (self.work / "left-over").unlink()
        self.remote.return_value = self.second
        self.assert_refused("not the pushed head")

    def test_review_stays_closed_until_the_start_is_recovered_then_excludes_the_author(self):
        review = CommandCase()
        review.setUp()
        self.addCleanup(review.doCleanups)
        tracking = review.tracking
        tracking.heads, tracking.runs[1]["head_sha"] = {"task/14": self.head}, self.head
        tracking.ancestry = {base: {self.head: False} for base in (self.base, self.first, self.second)}
        tracking.coder_sessions = self.sessions()

        code, output = review.invoke("review", self.head)

        self.assertEqual((code, review.orca.starts), (1, []))
        self.assertIn("coder session 2 of 3 has no recorded starting commit", output)
        self.assertNotIn("ctx_", output)

        self.assertEqual(self.repair(self.proof())[0], 0)
        tracking.coder_sessions = self.sessions()
        code, output = review.invoke("review", self.head)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in review.orca.starts], ["claude-sonnet-5-5"])
        self.assertEqual(tracking.authors["reviewer"], TIER_ROUTE)
        self.assertFalse(tracking.lease("reviewer")["same_model_fallback"])
        self.assertNotEqual(self.head, SHA)
