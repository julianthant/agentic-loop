import json
from dataclasses import replace
from unittest.mock import patch

from fleet.github.batch import publish_batch
from fleet.github.landing import LandingPulls
from fleet.loop.run import batch_landing, landing_cycle, landing_switch
from fleet.loop.run.landing import LandingWait
from fleet.store import StoreError, open_project

from .support import REPO
from .test_batch_landing import PREFIX
from .test_batch_red import BatchRedCase
from .test_rounds import BRANCH

BATCH = f'landing_mode = "batch"\nlanding_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n'


class LandingCycleCase(BatchRedCase):
    def setUp(self):
        self.member_pulls = {}
        super().setUp()
        self.configure("")
        self.add_members(2)
        self.merges = []
        self.enterContext(patch("fleet.github.landing.LandingPulls.cli", autospec=True, side_effect=self.gh))
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_contexts", return_value={"checks"}))
        self.enterContext(patch("fleet.finish.owned.remove_one"))

    def mode(self):
        return self.store.landing_mode(REPO)

    def drain(self, **options):
        return landing_switch.drain(self.project, **options)

    def switch(self, mode, **options):
        return landing_switch.switch(self.project, mode, **options)

    def activate(self):
        self.configure(BATCH)
        self.drain()
        self.switch("batch")

    def cutover_head(self):
        self.command("switch", BRANCH)
        folder = self.worktree / ".github" / "workflows"
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("ci.yml", "batch.yml"):
            (folder / name).write_text("on: pull_request\n", encoding="utf-8")
        (self.worktree / "fleet.toml").write_text(BATCH + self.serial, encoding="utf-8")
        self.command("add", ".")
        self.command("commit", "-m", "Enable batch landing")
        head = self.command("rev-parse", "HEAD")
        self.command("push", "origin", BRANCH)
        self.row["body"] = self.row["body"].replace("Owned paths: task.txt", "Owned paths: task.txt, fleet.toml, .github/")
        self.row["body"] = self.row["body"].replace("Kind: backend", "Kind: ui")
        with self.store._connection as db:
            db.execute("UPDATE tickets SET head_sha = ? WHERE issue = 1", (head,))
        for run in self.tracking.workflow_runs.values():
            if run.get("head_sha") == self.reviewed:
                run["head_sha"] = head
        self.reviewed = head
        self.pulls[BRANCH].update(headRefOid=head)
        return head

    def change_base(self):
        path = self.project.root / "fleet.toml"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace('base_branch = "main"', 'base_branch = "other"'), encoding="utf-8")

    def add_members(self, *numbers):
        super().add_members(*numbers)
        self.pulls = {branch: LandingPulls(REPO, branch, "main").find() for branch in (BRANCH, "task/extra-2")}
        for pull in self.pulls.values():
            pull["state"] = "OPEN"
        self.member_pulls = self.pulls

    def github_query(self, query, variables):
        branch = variables.get("branch", "")
        if branch.startswith(PREFIX):
            nodes = [{"headRefOid": self.remote_sha(branch)} | pull for pull in self.batch_pulls
                     if pull["headRefName"] == branch]
            return {"repository": {"pullRequests": {"nodes": nodes}}}
        if pull := self.member_pulls.get(branch):
            return {"repository": {"pullRequests": {"nodes": [pull]}}}
        return super().github_query(query, variables)

    def github_rest(self, method, path, fields):
        if method == "PATCH" and fields == {"state": "closed"}:
            number = int(path.split("/")[-1])
            if "/issues/" in path:
                target = self.tracking.issue(None, number)
                target["state"] = "closed"
            else:
                pulls = [*self.member_pulls.values(), *self.batch_pulls]
                target = next(pull for pull in pulls if pull["number"] == number)
                target["state"] = "CLOSED"
            return target
        return super().github_rest(method, path, fields)

    def gh(self, pulls, verb, number, *args):
        [pull] = [pull for pull in self.batch_pulls if pull["headRefName"] == pulls.branch]
        self.assertEqual(number, pull["number"])
        if verb == "ready":
            pull["isDraft"] = False
            return
        with open_project(self.project.database) as store:
            batch = store.landing_batch()
        self.assertEqual(args, ("--merge", "--match-head-commit", batch["built_head"]))
        self.merges.append(number)
        sha = self.command("-c", "user.name=Fleet", "-c", "user.email=fleet@localhost", "commit-tree",
                           batch["built_head"] + "^{tree}", "-p", batch["base"], "-p", batch["built_head"],
                           "-m", "Batch merge", path=self.remote)
        self.command("update-ref", "refs/heads/main", sha, path=self.remote)
        pull.update(state="MERGED", mergeCommit={"oid": sha})

    def cycle(self, times=1):
        for _ in range(times):
            landing_cycle.step(self.loop, self.project)
        return self.store.landing_batch()

    def green(self, number=201):
        batch = self.store.landing_batch()
        self.assertEqual((batch["stage"], batch["blockers"]), ("checking", []))
        self.tracking.workflow_runs[str(number)] = self.batch_run(batch, number)
        self.batch_pulls[-1].update(mergeCommit=None, mergeable="MERGEABLE", mergeStateStatus="CLEAN",
                                   baseRefOid=batch["base"])
        self.required.return_value = (False, [{"name": "checks", "bucket": "pass",
                                               "link": f"/actions/runs/{number}/job/1"}])
        return batch

    def move_base(self):
        self.command("switch", "main")
        base = self.commit_file("later.txt", "later\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        return base


class LandingCycleTest(LandingCycleCase):
    def test_batch_settings_without_a_switch_leave_the_loop_serial(self):
        self.configure(BATCH)
        landing_cycle.submit(self.loop, self.project)
        self.jobs.wait(5)
        self.assertIsNone(self.cycle())
        self.assertEqual(self.mode()["mode"], "serial")
        with patch("fleet.loop.run.landing.advance") as advance:
            landing_cycle.advance(self.loop, self.project, self.ticket(), self.mode())
        self.assertIsNone(advance.call_args.args[1].landing)

    def test_green_multi_member_batch_lands_once_across_a_lost_push_reply_and_restarts(self):
        self.activate()

        def lost(*args):
            publish_batch(*args)
            raise OSError("lost reply")

        with patch("fleet.loop.run.batch_landing.publish_batch", side_effect=lost) as push:
            batch = self.cycle()
        self.assertEqual((batch["stage"], self.issues(batch), push.call_count, self.posts), ("checking", [2, 1], 1, 1))
        self.green()
        with open_project(self.project.database) as reopened:
            self.assertEqual(reopened.landing_batch(), batch)
        self.assertIsNone(self.cycle(8))
        self.assertEqual(self.merges, [40])
        self.assertEqual(self.store.landing_batch(batch["generation"])["receipts"]["members"], {"22": "done", "16": "done"})
        self.assertEqual([row["state"] for row in self.tracking.rows], ["closed", "closed"])
        self.assertEqual(self.store.ticket_rounds(REPO), {})

    def test_moved_base_rebuilds_the_batch_before_it_merges(self):
        self.activate()
        first = self.cycle()
        self.green()
        base = self.move_base()
        second = self.cycle()
        self.assertEqual((second["generation"], second["base"], second["stage"], second["run"]),
                         (first["generation"] + 1, base, "checking", None))
        self.assertEqual(self.merges, [])
        self.green(202)
        self.assertIsNone(self.cycle(8))
        self.assertEqual(self.merges, [40])

    def test_red_batch_splits_and_a_drain_finishes_only_its_saved_halves(self):
        self.activate()
        batch = self.cycle()
        sample = self.batch_run(batch, 201, conclusion="failure")
        self.tracking.workflow_runs["201"] = sample
        self.job_rows[201] = [self.job(sample)]
        self.cycle()
        left = self.cycle()
        self.assertEqual((self.issues(left), self.pending(left)), ([2], [[1]]))
        self.drain()
        self.green(202)
        right = self.cycle(6)
        self.assertEqual((right["generation"], self.issues(right)), (left["generation"] + 1, [1]))
        self.green(203)
        self.assertIsNone(self.cycle(8))
        self.assertEqual(self.merges, [40, 40])
        self.assertEqual(self.switch("serial")["mode"], "serial")

    def test_drain_cuts_nothing_and_rollback_returns_to_serial_at_the_idle_boundary(self):
        self.activate()
        batch = self.cycle()
        self.drain()
        with self.assertRaisesRegex(RuntimeError, f"generation {batch['generation']}"):
            self.switch("serial")
        self.assertEqual(self.mode()["mode"], "batch")
        self.assertFalse(self.store.take_landing_slot(self.ticket()))
        self.green()
        self.assertIsNone(self.cycle(8))
        self.switch("serial")
        self.assertEqual((self.mode()["mode"], self.mode()["phase"]), ("serial", "steady"))
        self.assertIsNone(self.cycle())

    def test_rollback_lets_the_serial_lander_take_the_slot_again(self):
        self.activate()
        self.assertFalse(self.store.take_landing_slot(self.ticket()))
        self.drain()
        self.switch("serial")
        self.assertTrue(self.store.take_landing_slot(self.ticket()))

    def test_changed_settings_stop_new_cuts_and_keep_the_active_batch_on_its_saved_settings(self):
        self.activate()
        self.configure(BATCH.replace("batch.yml", "ci.yml"))
        self.assertIsNone(self.cycle())
        [flag] = landing_cycle.flags(self.loop, self.project, [self.ticket()], {})
        self.assertIn("fleet.toml", flag["reason"])
        self.configure(BATCH)
        self.assertEqual(self.cycle()["stage"], "checking")
        self.configure("")
        self.green()
        self.assertIsNone(self.cycle(8))
        self.assertEqual(self.merges, [40])

    def test_broken_live_settings_stop_new_cuts_and_let_the_active_batch_finish(self):
        broken = ('landing_mode = "batch"\n', BATCH.replace("batch.yml", "gone.yml"))
        self.activate()
        for keys in broken:
            with self.subTest(keys=keys):
                self.configure(keys)
                self.assertIsNone(self.cycle())
        self.configure(BATCH)
        batch = self.cycle()
        for keys in broken:
            with self.subTest(keys=keys):
                self.configure(keys)
                self.assertEqual(self.cycle(), batch)
        self.green()
        self.assertIsNone(self.cycle(8))
        self.assertEqual(self.merges, [40])

    def test_cutover_waits_to_cut_until_the_live_settings_load(self):
        head = self.cutover_head()
        self.drain()
        self.switch("batch", head=head, cutover=1, others=[2])
        self.configure('landing_mode = "batch"\n')
        self.assertIsNone(self.cycle())
        [flag] = landing_cycle.flags(self.loop, self.project, [self.ticket()], {})
        self.assertIn("does not load", flag["reason"])
        self.configure("")
        self.assertEqual(self.cycle()["stage"], "checking")

    def test_an_active_batch_without_saved_settings_never_uses_the_live_ones(self):
        self.activate()
        batch = self.cycle()
        self.green()
        posts = self.posts
        with self.store._connection as db:
            db.execute("UPDATE landing_modes SET record = ?", (json.dumps(self.mode() | {"settings": None}),))
        with self.assertRaisesRegex(StoreError, "corrupt"):
            self.cycle()
        with self.store._connection as db:
            db.execute("DELETE FROM landing_modes")
        self.assertEqual(self.cycle(), batch)
        self.assertEqual((self.merges, self.posts), ([], posts))

    def test_a_damaged_cutover_stops_the_paused_loop_without_a_crash_or_a_write(self):
        self.activate()
        batch = self.cycle()
        self.green()
        posts, record = self.posts, self.mode() | {"phase": "cutover", "cutover": None}
        with self.store._connection as db:
            db.execute("UPDATE landing_modes SET record = ?", (json.dumps(record),))
        self.loop.paused = True
        for _ in range(2):
            self.check()
        with self.assertRaisesRegex(StoreError, "corrupt"):
            self.cycle()
        self.assertEqual((self.store.landing_batch(), self.merges, self.posts), (batch, [], posts))

    def assert_drift_during_selection_reserves_nothing(self, live):
        select = batch_landing.candidates
        for keys in ('landing_mode = "batch"\n', None):
            with self.subTest(keys=keys):
                found = []

                def drift(*args, keys=keys, found=found):
                    found.extend(select(*args))
                    self.change_base() if keys is None else self.configure(keys)
                    return found

                with patch("fleet.loop.run.batch_landing.candidates", side_effect=drift):
                    self.assertIsNone(self.cycle())
                self.assertEqual(len(found), 2)
                self.assertEqual(self.store.landing_slot(), [])
                self.configure(live)
        self.assertEqual(self.cycle()["generation"], 1)

    def test_settings_that_change_during_selection_reserve_no_steady_batch(self):
        self.activate()
        self.assert_drift_during_selection_reserves_nothing(BATCH)

    def test_settings_that_change_during_selection_reserve_no_cutover_batch(self):
        head = self.cutover_head()
        self.drain()
        self.switch("batch", head=head, cutover=1, others=[2])
        self.assert_drift_during_selection_reserves_nothing("")

    def test_paused_loop_starts_no_batch_after_a_plain_switch(self):
        self.activate()
        self.loop.paused = True
        for _ in range(2):
            self.check()
        self.assertIsNone(self.store.landing_batch())


class BatchPrepareTest(LandingCycleCase):
    def prepare(self):
        landing_cycle.advance(self.loop, self.project, self.ticket(), self.mode())

    def test_first_push_round_gets_an_owned_draft_with_matching_metadata(self):
        self.activate()
        with patch("fleet.github.landing.LandingPulls.find", return_value=None), \
                patch("fleet.github.landing.LandingPulls.create", return_value={"number": 16}) as create:
            self.prepare()
        create.assert_called_once_with("Reviewed task evidence", "Closes #1\n\nReviewed task evidence.")
        self.assertEqual(self.store.landing_slot(), [])
        stale = self.pulls[BRANCH] | {"title": "Old"}
        with patch("fleet.github.landing.LandingPulls.find", return_value=stale), \
                patch("fleet.github.landing.LandingPulls.rewrite") as rewrite:
            self.prepare()
        rewrite.assert_called_once_with(16, "Reviewed task evidence", "Closes #1\n\nReviewed task evidence.")
        self.assertEqual(self.ticket().state, "push")

    def assert_prepares_only_with_a_matching_checkout(self, keys):
        stale = self.pulls[BRANCH] | {"title": "Old"}
        for drift in (self.change_base, lambda: self.configure('landing_mode = "batch"\n')):
            drift()
            for found in (None, stale):
                with self.subTest(drift=drift, found=found), \
                        patch("fleet.github.landing.LandingPulls.find", return_value=found), \
                        patch("fleet.github.landing.LandingPulls.create") as create, \
                        patch("fleet.github.landing.LandingPulls.rewrite") as rewrite:
                    with self.assertRaisesRegex(LandingWait, "fleet.toml"):
                        self.prepare()
                    create.assert_not_called()
                    rewrite.assert_not_called()
            self.configure(keys)
        with patch("fleet.github.landing.LandingPulls.find", return_value=stale), \
                patch("fleet.github.landing.LandingPulls.rewrite") as rewrite:
            self.prepare()
        rewrite.assert_called_once()

    def test_configuration_drift_after_a_switch_writes_no_pull_request(self):
        self.activate()
        self.assert_prepares_only_with_a_matching_checkout(BATCH)

    def test_configuration_drift_after_a_pinned_switch_writes_no_pull_request(self):
        head = self.cutover_head()
        self.drain()
        self.switch("batch", head=head, cutover=1, others=[2])
        self.assert_prepares_only_with_a_matching_checkout("")

    def test_pending_gate_sends_one_gate_round_before_the_batch(self):
        self.activate()
        self.row["body"] = self.row["body"].replace("Gate: none", "Gate: copy proof")
        self.prepare()
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds), ("landing_retry", 0))
        self.assertIn("copy proof gate", ticket.notes)

    def test_active_members_are_left_alone_while_another_ticket_prepares(self):
        self.activate()
        self.cycle()
        with patch("fleet.loop.run.batch_prepare.prepare") as prepare:
            self.prepare()
            prepare.assert_not_called()
            waiting = replace(self.ticket(), issue=9)
            self.assertFalse(self.store.blocks_landing(waiting, replace(self.project, landing=self.mode())))
