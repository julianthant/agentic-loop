from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from unittest.mock import patch

from fleet.loop.run import Loop, backstop, tells
from fleet.store import open_project
from fleet.tracking.api.attention import operator_decisions, question_sample, wait_reasons

from .parked import ParkedCase
from .support import MACHINE, quiet_pull, row

WAKE = ("send_text", "term_old_1")
SEAT = {"dispatch": "ctx_old_1", "terminal": "term_old_1"}


class RulingCase(ParkedCase):
    def setUp(self):
        super().setUp()
        stores = self.enterContext(ExitStack())
        for module in (backstop, tells):
            stores.enter_context(patch.object(module, "open_project", partial(open_project, clock=self.clock)))
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        self.event("prompt")

    def store(self):
        return open_project(self.project.database, clock=self.clock)

    def event(self, kind, **seat):
        self.clock.now += 2
        with self.store() as store:
            store.update_lease(1, "coder", **(seat or SEAT), event={"kind": kind})

    def ask(self, question, *, reply=True):
        self.clock.now += 2
        with self.store() as store:
            self.assertTrue(store.open_owned_question(f"ask:{question}", 1, "coder", **SEAT))
            self.assertTrue(store.finish_owned_question(f"ask:{question}", 1, "coder", *SEAT.values(), question))
        if reply:
            self.reply(question)

    def reply(self, question, after=2):
        self.clock.now += after
        with self.store() as store:
            self.assertEqual(store.question_delivered(question, SEAT["dispatch"]), 1)

    def rule(self, body="Ruling: proceed with msg_1.", author="OWNER", after=2):
        self.clock.now += after
        self.ruling(author, self.clock.now, number=1)
        self.tracking.rows[0]["comments"][-1]["body"] = body

    def park(self, text="Waiting on: operator", **seat):
        self.clock.now += 53
        self.tracking.rows[0]["card"]["step"] = {"text": text}
        with self.store() as store:
            store.note_step(1, "coder", *(seat or SEAT).values(), text)

    def park_idle(self, text="Waiting on: operator"):
        self.park(text)
        self.event("stop")

    def expect_wakes(self, count):
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [WAKE] * count)

    def listed(self):
        ticket = self.tracking.rows[0]
        with self.store() as store:
            _, questions = question_sample(store, store.list_leases(), None, self.clock.now)
        return [decision["text"] for decision in operator_decisions(
            ticket | {"leases": self.leases()}, questions[1], wait_reasons(ticket))]

    def restart_loop(self):
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet",
                         clock=self.clock, jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=quiet_pull)

    def replace_worker(self):
        [lease] = self.leases()
        seat = {"dispatch": "ctx_new_1", "terminal": "term_old_2"}
        self.orcas["mac"].lease_terminals[seat["dispatch"]] = seat["terminal"]
        with self.store() as store:
            self.assertTrue(store.restart_session(lease, replace(lease.session, **seat)))
        return seat
