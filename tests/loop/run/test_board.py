from fleet.store import open_project

from .support import LoopCase, REPO, row


class BoardTest(LoopCase):
    def test_hold_labels_prevent_start_restart_and_dependency_resume(self):
        self.tracking.rows = [row(i) | {"labels": [{"name": label}]}
                              for i, label in enumerate(("held", "later") * 3, 1)]
        for issue in range(3, 7):
            self.open_lease(issue=issue, age=1200)
        with open_project(self.project.database) as store:
            for lease in store.list_leases():
                if lease.issue >= 5:
                    store.complete_round(REPO, lease.issue, dispatch=lease.session.dispatch,
                                         terminal=lease.session.terminal, branch="task/a", worktree="/saved",
                                         blocked="Waiting on: ticket:7")
        self.tracking.rows.append(row(7) | {"state": "closed"})
        for _ in range(2):
            actions = self.check()["actions"]
            self.assertFalse([a for a in actions if a["kind"] in ("start", "restart", "resume_blocked")])
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.orcas["mac"].workers, [])

    def test_status_changes_once_per_transition(self):
        active, blocked, parked, held, done, todo, pending = [row(i) for i in range(1, 8)]
        self.tracking.rows = [active, blocked, parked, held, done, todo, pending]
        self.open_lease(issue=1, age=60)
        self.open_lease(issue=3, age=60)
        self.open_lease(issue=7, age=60)
        with open_project(self.project.database) as store:
            lease = next(item for item in store.list_leases() if item.issue == 7)
            store.complete_round(REPO, 7, dispatch=lease.session.dispatch, terminal=lease.session.terminal,
                                 branch="task/a", worktree="/saved", pushed="a" * 40)
        blocked["blocked_by"] = [{"number": 1, "state": "OPEN"}]
        parked["card"]["step"] = {"text": "Waiting on: operator"}
        held["labels"] = [{"name": "held"}]
        done["state"] = "closed"
        todo["milestone"] = None
        todo["card"]["status"]["name"] = "Blocked"
        self.check()
        self.check()
        self.assertCountEqual([(n, value) for n, field, value in self.tracking.cards if field == "status"],
                              [(1, "Active"), (2, "Blocked"), (3, "Waiting"), (4, "Held"),
                               (5, "Done"), (6, "Todo"), (7, "Active")])

    def test_replacing_and_clearing_wait_reasons_preserves_other_labels(self):
        self.open_lease(age=60)
        ticket = self.tracking.rows[0]
        ticket["labels"] = [{"name": name} for name in ("keep", "wait:old", "wait:host", "tier:hard")]
        for detail, reason in (("operator", "operator"), ("host down", "host"), ("mac unavailable", "host"),
                               ("ci", "ci"), ("issue:2", "ticket"), ("ticket:4", "ticket"),
                               ("recurrence of crash", "evidence"), ("traced CI failure", "evidence"), (None, None)):
            ticket["card"]["step"] = {"text": f"Waiting on: {detail}" if detail else "Working"}
            self.check()
            self.assertEqual(ticket["card"]["status"]["name"], "Waiting" if reason else "Active")
            expected = {"keep", "tier:normal", "kind:backend"}
            if reason:
                expected.add("wait:" + reason)
            self.assertEqual({label["name"] for label in ticket["labels"]}, expected)

    def test_pause_still_projects_status_without_releasing_workers(self):
        self.open_lease(age=60)
        self.tracking.rows[0]["labels"] = [{"name": "held"}]
        self.loop.paused = True
        self.check()
        self.assertEqual(self.tracking.cards, [(1, "status", "Held")])
        self.assertEqual(len(self.leases()), 1)

    def test_held_status_does_not_wait_for_an_unreachable_worker_to_stop(self):
        self.open_lease(age=60, host="offline", account="acct-pc")
        self.tracking.rows[0]["labels"] = [{"name": "held"}]
        self.check()
        self.assertEqual(self.tracking.cards, [(1, "status", "Held")])

    def test_in_flight_rounds_ignore_a_previous_coder_wait(self):
        from .test_actions import WITH_THE_LOOP, seed_round

        self.loop.paused = True
        for state in WITH_THE_LOOP:
            with self.subTest(state=state):
                seed_round(self.project.database, REPO, 1, state)
                ticket = row(1, "Waiting")
                ticket["card"]["step"] = {"text": "Waiting on: operator"}
                ticket["labels"] = [{"name": "wait:operator"}]
                self.tracking.rows = [ticket]
                self.check()
                self.assertEqual(ticket["card"]["status"]["name"], "Active")
                self.assertFalse(any(label["name"].startswith("wait:") for label in ticket["labels"]))
