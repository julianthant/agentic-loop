import json
from dataclasses import replace
from threading import Thread
from unittest.mock import patch

from fleet.loop.run import landing, landing_cycle
from fleet.loop.run.advisor import advisor_lock
from fleet.store import LeaseSession, StoreError
from fleet.store.landing import GATE_DONE
from fleet.store.landing_batch import landing_status

from .support import REPO, ROUTE
from .test_batch_landing import PREFIX
from .test_landing_cycle import BATCH, LandingCycleCase
from .test_rounds import BRANCH

SETTINGS = {"landing_mode": "batch", "landing_batch_prefix": PREFIX, "landing_batch_workflow": "batch.yml"}


class LandingSwitchTest(LandingCycleCase):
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

    def test_a_pinned_switch_needs_a_live_checkout_that_loads_and_matches(self):
        head = self.cutover_head()
        self.activate()
        self.drain()
        before = self.mode()
        for drift in (self.change_base, lambda: self.configure('landing_mode = "batch"\n')):
            with self.subTest(drift=drift):
                drift()
                with self.assertRaisesRegex(RuntimeError, "fleet.toml"):
                    self.switch("batch", head=head, cutover=1, others=[2])
                self.assertEqual(self.mode(), before)
                self.configure("")
        self.assertEqual(self.switch("batch", head=head, cutover=1, others=[2])["phase"], "cutover")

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

    def test_contradictory_pins_prepare_select_and_reserve_nothing(self):
        head = self.cutover_head()
        self.drain()
        good = self.switch("batch", head=head, cutover=1, others=[2])
        moved = good["cutover"] | {"heads": [[1, head], [1, self.base]]}
        twice = good["cutover"] | {"heads": [[1, head], [1, head]]}
        for damage in ({"cutover": moved}, {"cutover": twice}, {"phase": "steady"}):
            record = json.dumps(good | damage)
            with self.subTest(damage=damage), self.store._connection as db:
                db.execute("UPDATE landing_modes SET record = ?", (record,))
            with self.subTest(damage=damage), \
                    patch("fleet.loop.run.batch_landing.candidates") as candidates, \
                    patch("fleet.loop.run.batch_prepare.prepare") as prepare:
                for paused in (True, False):
                    self.loop.paused = paused
                    with self.assertRaisesRegex(StoreError, "corrupt"):
                        self.cycle()
                    with self.assertRaisesRegex(StoreError, "corrupt"):
                        landing_cycle.advance(self.loop, self.project, self.ticket(), good)
                candidates.assert_not_called()
                prepare.assert_not_called()
                self.assertEqual((self.store.landing_slot(), self.store.landing_batch()), ([], None))
                self.assertEqual(self.store._connection.execute("SELECT record FROM landing_modes").fetchone()[0], record)
        with self.store._connection as db:
            db.execute("UPDATE landing_modes SET record = ?", (json.dumps(good),))
        self.assertEqual(self.issues(self.cycle()), [2, 1])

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
                landing_cycle.advance(self.loop, self.project, state, self.mode())
            self.assertEqual({call.args[2].issue for call in advance.call_args_list}, {1})

    def delayed(self, change):
        real = landing.advance

        def late(loop, project, state):
            change()
            real(loop, project, state)

        with patch("fleet.loop.run.landing.advance", side_effect=late), \
                patch("fleet.loop.run.batch_prepare.prepare") as prepare, \
                patch("fleet.loop.run.landing.check_landing") as serial:
            landing_cycle.advance(self.loop, self.project, self.ticket(), self.mode())
        prepare.assert_not_called()
        serial.assert_not_called()

    def test_a_job_queued_before_a_switch_writes_nothing_after_it(self):
        self.configure(BATCH)
        self.delayed(self.activate)
        self.assertEqual(self.mode()["mode"], "batch")
        self.delayed(self.drain)
        self.assertEqual((self.ticket().state, self.store.landing_slot()), ("push", []))

    def queued(self, pending):
        with patch.object(self.loop.jobs, "submit") as submit:
            landing_cycle.paused(self.loop, self.project, pending, {}, {})
        return [call.args[1] for call in submit.call_args_list if call.args[0][1].startswith("round ")]

    def test_a_cutover_job_queued_before_a_rollback_never_starts_serial_landing(self):
        self.loop.paused = True
        head = self.cutover_head()
        self.drain()
        self.switch("batch", head=head, cutover=1, others=[2])
        [job] = self.queued([self.ticket()])
        self.drain()
        self.switch("serial")
        job()
        self.assertEqual((self.ticket().state, self.store.landing_slot()), ("push", []))
        landing_cycle.advance(self.loop, self.project, self.ticket(), self.mode())
        self.assertEqual((self.ticket().state, self.store.landing_slot()), ("push", []))

    def test_a_paused_drain_advances_only_the_push_that_already_holds_the_slot(self):
        self.assertTrue(self.store.take_landing_slot(self.ticket()))
        self.loop.paused = True
        self.drain()
        states = self.store.ticket_rounds(REPO)
        jobs = self.queued(list(states.values()))
        self.assertEqual(len(jobs), 1)
        landing_cycle.advance(self.loop, self.project, states[2], self.mode())
        self.assertEqual(self.store.landing_slot(), [(REPO, 1, True)])
        jobs[0]()
        self.assertEqual(self.ticket().state, "landing")

    def start_batch_gate(self):
        self.activate()
        with self.store._connection as db:
            db.execute("UPDATE tickets SET landing_base = ? WHERE issue = 1", (self.base,))
        self.row["body"] = self.row["body"].replace("Gate: none", "Gate: copy proof")
        landing_cycle.advance(self.loop, self.project, self.ticket(), self.mode())
        self.assertEqual(self.ticket().state, "landing_retry")
        session = LeaseSession("ctx-gate", "term-gate", "mac", "acct-mac", ROUTE, "normal")
        self.assertTrue(self.store.open_round_lease(self.ticket(), session, managed=False, base=self.base))

    def hand_back_gate(self):
        self.store.complete_round(REPO, 1, dispatch="ctx-gate", terminal="term-gate", branch=BRANCH,
                                  worktree=str(self.worktree), pushed=self.reviewed)
        self.assertTrue(self.ticket().notes.startswith(GATE_DONE))

    def roll_back(self):
        self.drain()
        self.switch("serial")

    def assert_serial_queue(self, *steps):
        with patch("fleet.loop.run.landing.stop_confirmed", return_value=True), \
                patch("fleet.loop.run.landing.check_landing") as check:
            self.start_batch_gate()
            for step in steps:
                step()
            self.assertEqual((self.ticket().state, self.ticket().landing_base), ("landing", None))
            self.assertTrue(self.store.take_landing_slot(self.store.ticket_round(REPO, 2)))
            for _ in range(2):
                landing_cycle.advance(self.loop, self.project, self.ticket(), self.mode())
            check.assert_not_called()
        self.assertEqual((self.ticket().state, self.ticket().blocked), ("push", None))
        self.assertEqual(self.store.landing_slot(), [(REPO, 2, True), (REPO, 1, False)])

    def test_a_gate_returned_before_the_rollback_waits_for_the_serial_slot(self):
        self.assert_serial_queue(self.hand_back_gate, self.roll_back)

    def test_a_gate_returned_after_the_rollback_waits_for_the_serial_slot(self):
        self.assert_serial_queue(self.roll_back, self.hand_back_gate)

    def test_a_mode_change_waits_for_a_running_landing_job(self):
        change = Thread(target=self.drain)
        with advisor_lock(REPO, 1):
            change.start()
            change.join(0.5)
            self.assertTrue(change.is_alive())
            self.assertEqual(self.mode()["phase"], "steady")
        change.join(10)
        self.assertEqual(self.mode()["phase"], "draining")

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
