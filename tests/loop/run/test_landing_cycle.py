from dataclasses import replace
from threading import Thread
from unittest.mock import patch

from fleet.github.batch import publish_batch
from fleet.github.landing import LandingPulls
from fleet.loop.run import landing, landing_cycle, landing_switch
from fleet.loop.run.advisor import advisor_lock
from fleet.store import open_project
from fleet.store.landing_batch import landing_status

from .support import REPO
from .test_batch_landing import PREFIX
from .test_batch_red import BatchRedCase
from .test_rounds import BRANCH

BATCH = f'landing_mode = "batch"\nlanding_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n'
SETTINGS = {"landing_mode": "batch", "landing_batch_prefix": PREFIX, "landing_batch_workflow": "batch.yml"}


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
            landing_cycle.advance(self.loop, self.project, self.ticket())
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

    def test_abandon_closes_the_exact_open_batch_and_rejects_an_older_generation(self):
        self.activate()
        batch = self.cycle()
        with self.assertRaisesRegex(RuntimeError, "not the active batch"):
            self.drain(abandon=batch["generation"] + 1)
        self.assertEqual(self.mode()["phase"], "steady")
        self.drain(abandon=batch["generation"])
        self.assertEqual(self.batch_pulls[0]["state"], "CLOSED")
        self.assertIsNone(self.store.landing_batch())
        self.assertIsNone(self.store.update_batch(batch, stage="tested"))
        self.assertFalse(self.store.finish_batch(batch, record_cleanup=True))
        self.assertEqual(self.store.landing_batch(batch["generation"])["receipts"]["cleanup"]["head"], batch["built_head"])
        self.assertIsNone(self.cycle())

    def test_abandon_refuses_a_batch_that_merged_or_has_an_unconfirmed_write(self):
        self.activate()
        batch = self.cycle()
        held = self.store.update_batch(batch, operation={"merge": 40})
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            self.drain(abandon=batch["generation"])
        self.store.update_batch(held, operation=None)
        self.batch_pulls[0]["state"] = "MERGED"
        with self.assertRaisesRegex(RuntimeError, "merged"):
            self.drain(abandon=batch["generation"])
        self.assertIsNotNone(self.store.landing_batch())

    def test_abandon_closes_only_the_recorded_pull_and_needs_its_closed_readback(self):
        self.activate()
        batch = self.cycle()
        good = dict(self.batch_pulls[0])
        replacement = good | {"number": 41, "id": "PR_41"}
        for pulls in ([], [replacement], [good, replacement], [good | {"headRefOid": self.base}],
                      [good | {"baseRefName": "other"}], [good | {"id": "PR_X"}]):
            with self.subTest(pulls=pulls), patch("fleet.github.landing.LandingPulls.close") as close:
                self.batch_pulls = pulls
                with self.assertRaisesRegex(RuntimeError, "recorded pull request"):
                    self.drain(abandon=batch["generation"])
                close.assert_not_called()
                self.assertEqual(self.store.landing_batch(), batch)
        self.batch_pulls = [good]
        for after in ([], [good], [good | {"state": "CLOSED", "id": "PR_X"}]):
            def close(pulls, resource, number, after=after):
                self.batch_pulls = after

            with self.subTest(after=after), patch("fleet.github.landing.LandingPulls.close", autospec=True, side_effect=close):
                self.batch_pulls = [good]
                with self.assertRaises(RuntimeError):
                    self.drain(abandon=batch["generation"])
                self.assertEqual(self.store.landing_batch(), batch)
        self.batch_pulls = [good]
        self.drain(abandon=batch["generation"])
        self.assertIsNone(self.store.landing_batch())

    def test_abandon_leaves_an_unrecorded_pull_open(self):
        self.activate()
        batch = self.cycle()
        unrecorded = self.store.update_batch(batch, pull=None)
        with patch("fleet.github.landing.LandingPulls.close") as close, self.assertRaisesRegex(RuntimeError, "not recorded"):
            self.drain(abandon=batch["generation"])
        close.assert_not_called()
        self.assertEqual(self.store.landing_batch(), unrecorded)

    def test_paused_drain_settles_a_ticket_closed_by_its_auto_merge(self):
        self.assertTrue(self.store.take_landing_slot(self.ticket()))
        self.assertTrue(self.store.enter_landing(self.ticket(), "landing", base=self.base))
        self.loop.paused = True
        self.drain()
        self.configure(BATCH)
        with self.assertRaisesRegex(RuntimeError, "#1"):
            self.switch("batch")
        pull = {"number": 16, "state": "MERGED", "base": {"ref": "main"},
                "head": {"ref": BRANCH, "sha": self.reviewed, "repo": {"full_name": REPO}}}
        self.tracking.pull_requests["16"] = pull
        self.row.update(state="closed", pull_request=pull, card={"status": {"name": "Done"}})
        starts = len(self.starts())
        for _ in range(2):
            self.check()
        self.assertEqual(list(self.store.ticket_rounds(REPO)), [2])
        self.assertEqual(self.switch("batch")["mode"], "batch")
        self.assertEqual(len(self.starts()), starts)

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

    def test_switch_needs_a_drain_settings_and_no_landing_round(self):
        self.configure(BATCH)
        with self.assertRaisesRegex(RuntimeError, "drain"):
            self.switch("batch")
        self.drain()
        self.assertTrue(self.store.enter_landing(self.ticket(), "landing", base=self.base))
        with self.assertRaisesRegex(RuntimeError, "#1"):
            self.switch("batch")
        self.assertTrue(self.store.settle_landing(self.ticket(), "push"))
        self.configure("")
        with self.assertRaisesRegex(RuntimeError, "landing_mode"):
            self.switch("batch")
        self.assertEqual(self.mode()["mode"], "serial")

    def test_an_interrupted_drain_can_be_cancelled(self):
        self.drain()
        self.assertFalse(self.store.take_landing_slot(self.ticket()))
        self.assertEqual(self.switch("serial")["phase"], "steady")
        self.assertTrue(self.store.take_landing_slot(self.ticket()))

    def test_cutover_head_lands_in_one_pinned_first_batch_while_the_loop_is_paused(self):
        self.loop.paused = True
        head = self.cutover_head()
        self.drain()
        record = self.switch("batch", head=head, cutover=1, others=[2])
        self.assertEqual((record["phase"], record["settings"]), ("cutover", SETTINGS))
        for _ in range(6):
            self.check()
            batch = self.store.landing_batch()
            if batch and batch["stage"] == "checking":
                break
        self.assertEqual((batch["stage"], self.issues(batch)), ("checking", [2, 1]))
        self.assertEqual(self.mode()["cutover"]["generation"], batch["generation"])
        self.assertEqual(len(self.leases()), 0)
        self.green()
        for _ in range(8):
            self.check()
        self.assertIsNone(self.store.landing_batch())
        self.assertEqual((self.merges, self.mode()["phase"]), ([40], "cutover"))
        self.configure(BATCH)
        self.check()
        self.assertEqual((self.mode()["phase"], self.mode()["cutover"]), ("steady", None))

    def test_cutover_waits_for_every_pinned_head_and_never_cuts_twice(self):
        head = self.cutover_head()
        self.drain()
        with self.assertRaisesRegex(RuntimeError, "reviewed head"):
            self.switch("batch", head=self.base, cutover=1, others=[2])
        self.switch("batch", head=head, cutover=1, others=[2])
        with patch.dict(self.tracking.rows[1], labels=[{"name": "held"}]):
            self.assertIsNone(self.cycle())
        batch = self.cycle()
        self.assertEqual(self.issues(batch), [2, 1])
        self.drain(abandon=batch["generation"])
        self.assertIsNone(self.cycle())
        self.assertEqual(self.switch("serial")["mode"], "serial")

    def test_cutover_prepares_only_the_pinned_heads(self):
        head = self.cutover_head()
        self.drain()
        self.switch("batch", head=head, cutover=1, others=[2])
        with self.store._connection as db:
            db.execute("UPDATE tickets SET head_sha = ? WHERE issue = 2", (self.base,))
        self.loop.paused = True
        states = self.store.ticket_rounds(REPO)
        with patch("fleet.loop.run.landing.advance") as advance:
            for _ in range(2):
                self.check()
            for state in (states[2], replace(states[1], issue=9)):
                landing_cycle.advance(self.loop, self.project, state)
            self.assertEqual({call.args[2].issue for call in advance.call_args_list}, {1})

    def delayed(self, change):
        real = landing.advance

        def late(loop, project, state):
            change()
            real(loop, project, state)

        with patch("fleet.loop.run.landing.advance", side_effect=late), \
                patch("fleet.loop.run.batch_prepare.prepare") as prepare, \
                patch("fleet.loop.run.landing.check_landing") as serial:
            landing_cycle.advance(self.loop, self.project, self.ticket())
        prepare.assert_not_called()
        serial.assert_not_called()

    def test_a_job_queued_before_a_switch_writes_nothing_after_it(self):
        self.configure(BATCH)
        self.delayed(self.activate)
        self.assertEqual(self.mode()["mode"], "batch")
        self.delayed(self.drain)
        self.assertEqual((self.ticket().state, self.store.landing_slot()), ("push", []))

    def test_a_mode_change_waits_for_a_running_landing_job(self):
        change = Thread(target=self.drain)
        with advisor_lock(REPO, 1):
            change.start()
            change.join(0.5)
            self.assertTrue(change.is_alive())
            self.assertEqual(self.mode()["phase"], "steady")
        change.join(10)
        self.assertEqual(self.mode()["phase"], "draining")

    def test_paused_loop_starts_no_batch_after_a_plain_switch(self):
        self.activate()
        self.loop.paused = True
        for _ in range(2):
            self.check()
        self.assertIsNone(self.store.landing_batch())

    def test_a_cut_prepared_before_a_mode_change_is_refused(self):
        self.activate()
        stale = self.mode()
        members = [{"issue": 1, "head": self.reviewed, "pull": 16}]
        self.drain()
        self.assertIsNone(self.store.start_batch(REPO, self.base, members, "late", "batch.yml", mode=stale))
        self.assertIsNone(self.store.start_batch(REPO, self.base, members, "late", "batch.yml", mode=self.mode()))

    def test_status_shows_the_saved_mode_only_after_a_transition(self):
        self.assertNotIn("landing", landing_status(self.project.database))
        self.drain()
        self.assertTrue(self.store.enter_landing(self.ticket(), "landing", base=self.base))
        view = landing_status(self.project.database)
        self.assertEqual((view["landing"]["phase"], view["undrained"]), ("draining", ["#1 is still landing"]))


class BatchPrepareTest(LandingCycleCase):
    def prepare(self):
        landing_cycle.advance(self.loop, self.project, self.ticket())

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
            self.assertFalse(self.store.blocks_landing(waiting, self.mode()))
