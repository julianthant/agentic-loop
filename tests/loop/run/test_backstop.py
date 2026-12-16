from datetime import datetime, timezone
from os import utime
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from fleet.loop.mail.registration import register
from fleet.loop.decide import PROMPT_AGE
from fleet.loop.run.backstop import PROGRESS_PROMPT, STUCK_SECONDS
from fleet.store import DecisionsStore, LeaseSession, open_project
from tests.loop.run.support import LoopCase, REPO, ROUTE, row

from .test_rounds import RoundCase


class IdleRoundBackstopTest(RoundCase):
    def idle_review(self):
        self.push()
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertTrue(store.settle_round_ci(store.ticket_round(REPO, 1), "coding"))
        self.clock.now += 900

    def test_idle_flag_appears_after_fifteen_minutes_and_repeats_as_one_decision(self):
        self.idle_review()
        decisions = DecisionsStore(self.accounts.path)
        self.assertEqual(self.check()["decisions"], [])
        self.clock.now += 1
        self.assertEqual([flag["reason"] for flag in self.check()["decisions"]],
                         ["idle round: coding for 15 min"])
        [decision] = decisions.list_decisions()
        self.clock.now += 60
        self.check()
        self.assertEqual(decisions.list_decisions(), [decision])
        self.open_lease(age=0)
        self.check()
        self.assertEqual(decisions.list_decisions(), [])

    def test_idle_flag_clears_when_round_moves_to_task_ci(self):
        self.idle_review()
        self.clock.now += 60
        decisions = DecisionsStore(self.accounts.path)
        self.check()
        self.assertEqual(len(decisions.list_decisions()), 1)
        self.open_lease(age=0)
        self.push(sha="2" * 40)
        self.check()
        self.assertEqual(decisions.list_decisions(), [])

    def test_an_open_dependency_suppresses_the_idle_flag(self):
        self.idle_review()
        self.tracking.rows[0]["blocked_by"] = [{"number": 2, "state": "OPEN"}]
        self.clock.now += 60
        self.assertEqual(self.check()["decisions"], [])

    def test_an_operator_wait_keeps_its_existing_flag(self):
        reason = "Waiting on: operator to select the correct base"
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        self.clock.now = self.ticket().updated_at + 961
        self.assertEqual([flag["reason"] for flag in self.check()["decisions"]], [reason])


class BackstopTest(LoopCase):
    def start(self, tier="normal"):
        self.tracking.rows = [row(status="In Progress") | {"comments": []}]
        self.tracking.branch_heads["task/a"] = "a" * 40
        self.session = LeaseSession("ctx_coder", "pane-coder", "mac", "acct-mac", ROUTE, tier)
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=self.session)

    def comment(self, body, author="OWNER"):
        at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        self.tracking.rows[0]["comments"].append({"body": body, "author_association": author, "created_at": at})
        self.clock.now += 1

    def fix(self, sha, tier):
        self.comment(f"REVIEW VERDICT: FIX {sha * 40}\nTier: {tier}\nFindings.")

    def flags(self):
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch=self.session.dispatch, terminal=self.session.terminal)
            [lease] = [current for current in store.list_leases() if (current.issue, current.role) == (1, "coder")]
            store.record_harness(lease, {"observed_at": self.clock.now,
                                         "turn": {"at": self.clock.now, "phase": "generating", "tools": {}}})
        self.check()
        return [flag["reason"] for flag in self.check()["decisions"]]

    def forwarded_requests(self):
        self.check()
        return [fields["request"] for name, fields in self.orcas["mac"].calls if name == "send_mail"]

    def test_three_fixes_flag_once_and_survive_a_new_commit(self):
        self.start()
        self.fix("a", "normal")
        self.fix("b", "normal")
        self.comment(f"REVIEW VERDICT: FIX {'c' * 40}\nTier: normal", author="NONE")
        self.assertEqual(self.flags(), [])
        self.fix("c", "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        self.assertEqual(self.leases()[0].session, self.session)
        self.tracking.branch_heads["task/a"] = "d" * 40
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        self.assertEqual([item.subject for item in DecisionsStore(self.accounts.path).list_decisions()],
                         ["#1 stuck: 3 FIX rounds"])
        self.fix("d", "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])

    def test_a_push_and_advice_request_before_the_next_check_do_not_hide_the_third_fix(self):
        self.start()
        self.fix("a", "normal")
        self.fix("b", "normal")
        self.assertEqual(self.flags(), [])
        self.fix("c", "normal")
        self.tracking.branch_heads["task/a"] = "d" * 40
        with open_project(self.project.database, clock=self.clock) as store:
            store.record_escalation(1, 1, "need advice")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])

    def test_a_withdrawn_cached_ruling_cannot_extend_progress_or_clear_flags(self):
        self.start()
        for sha in "abc":
            self.fix(sha, "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        with open_project(self.project.database) as store:
            before = store.backstop(1, "normal")
        issue = self.tracking.rows[0]
        withdrawn = issue | {"comments": list(issue["comments"])}
        self.clock.now += 10
        self.comment("Ruling: continue\nResets: FIX count")
        with patch.object(self.tracking, "fresh_issue", return_value=withdrawn) as fresh:
            self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
            fresh.assert_called_with(REPO, 1)
        with open_project(self.project.database) as store:
            after = store.backstop(1, "normal")
        self.assertEqual(after["progress_at"], before["progress_at"])
        self.assertEqual(after["flags"], before["flags"])

    def test_a_fix_ruling_clears_the_decision_and_the_next_three_fixes_raise_it_again(self):
        self.start()
        self.orcas["mac"].titles["operator-pane"] = "Operator session"
        register(self.accounts, "operator-pane")
        decisions = DecisionsStore(self.accounts.path)
        for sha in "abc":
            self.fix(sha, "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        self.assertEqual([item.subject for item in decisions.list_decisions()], ["#1 stuck: 3 FIX rounds"])
        [first_request] = self.forwarded_requests()
        [stuck] = decisions.list_decisions()
        orca = self.orcas["mac"]
        orca.inbox = [
            {"id": "decision-answer", "type": "question", "thread_id": stuck.forward_id, "body": "Investigating"},
            {"id": "worker-question", "type": "question", "body": "Which branch?"},
        ]
        self.check()
        [question] = [item for item in decisions.list_decisions() if item.kind == "question"]
        orca.inbox = [{"id": "worker-answer", "thread_id": question.forward_id, "body": "Use main"}]
        self.check()
        self.check()
        self.assertEqual([fields["message_id"] for name, fields in orca.calls if name == "reply"], ["worker-question"])
        self.assertEqual(decisions.list_decisions(), [stuck])
        self.assertEqual([line for line in self.logs if "decision-answer" in line],
                         ["fleet loop: mail decision-answer: ignored reply to a loop notification"])
        self.comment("Ruling: address the review findings\nResets: FIX count")
        self.assertEqual(self.flags(), [])
        self.assertEqual(decisions.list_decisions(), [])
        for sha in "de":
            self.fix(sha, "normal")
        self.assertEqual(self.flags(), [])
        self.fix("f", "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        self.assertEqual([item.subject for item in decisions.list_decisions()], ["#1 stuck: 3 FIX rounds"])
        [_, worker_request, next_request] = self.forwarded_requests()
        self.assertNotEqual(next_request, first_request)
        self.assertEqual(self.forwarded_requests(), [first_request, worker_request, next_request])

    def test_a_ruling_and_another_round_between_checks_refresh_the_listed_decision(self):
        self.start()
        self.orcas["mac"].titles["operator-pane"] = "Operator session"
        register(self.accounts, "operator-pane")
        decisions = DecisionsStore(self.accounts.path)
        for sha in "abc":
            self.fix(sha, "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        [first] = decisions.list_decisions()
        [first_request] = self.forwarded_requests()
        self.comment("Ruling: address the review findings\nResets: FIX count")
        for sha in "def0":
            self.fix(sha, "normal")
        self.assertEqual(self.flags(), ["stuck: 4 FIX rounds"])
        [next_round] = decisions.list_decisions()
        self.assertEqual(next_round.subject, "#1 stuck: 4 FIX rounds")
        self.assertGreater(next_round.received_at, first.received_at)
        [_, next_request] = self.forwarded_requests()
        self.assertNotEqual(next_request, first_request)
        self.assertEqual(self.forwarded_requests(), [first_request, next_request])

    def test_unrelated_rulings_leave_the_fix_count_and_decision_alone(self):
        self.start()
        self.fix("a", "normal")
        self.comment("Ruling: use the task workflow")
        self.fix("b", "normal")
        self.comment("Ruling: keep custody\nScope only\nResets: FIX count")
        self.fix("c", "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        self.comment("Ruling: keep current scope\nResets: FIX count ")
        self.comment("Ruling: reset\nResets: FIX count", author="NONE")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])

    def test_three_hours_without_commit_flag_once_and_clear_on_commit(self):
        self.start()
        self.orcas["mac"].titles["operator-pane"] = "Operator session"
        register(self.accounts, "operator-pane")
        self.assertEqual(self.flags(), [])
        self.clock.now += STUCK_SECONDS
        self.assertEqual(self.flags(), [])
        self.assertIn(("send_text", {"terminal": self.session.terminal, "text": PROGRESS_PROMPT}), self.orcas["mac"].calls)
        self.clock.now += PROMPT_AGE
        stuck = "stuck: no commit, progress note or card stage change"
        self.assertEqual(self.flags(), [stuck])
        self.assertEqual(self.flags(), [stuck])
        [first_request] = self.forwarded_requests()
        self.tracking.branch_heads["task/a"] = "b" * 40
        self.assertEqual(self.flags(), [])
        self.clock.now += STUCK_SECONDS
        self.assertEqual(self.flags(), [])
        self.clock.now += PROMPT_AGE
        self.assertEqual(self.flags(), [stuck])
        [_, next_request] = self.forwarded_requests()
        self.assertNotEqual(next_request, first_request)
        self.assertEqual(self.forwarded_requests(), [first_request, next_request])
        self.assertEqual(self.leases()[0].restarts, 0)

    def test_progress_note_and_card_stage_each_reset_the_progress_window(self):
        self.start()
        self.loop.progress_window = 30
        self.assertEqual(self.flags(), [])
        self.clock.now += 29
        note = self.project.root / "roadmap" / "tickets" / "1" / "progress.md"
        note.parent.mkdir(parents=True)
        note.write_text("Verified input ownership.\n", encoding="utf-8")
        utime(note, (self.clock.now, self.clock.now))
        self.assertEqual(self.flags(), [])
        self.clock.now += 29
        self.tracking.rows[0]["card"]["stage"] = {"name": "Reviewing"}
        self.assertEqual(self.flags(), [])
        self.clock.now += 29
        self.assertEqual(self.flags(), [])
        self.assertNotIn(("send_text", {"terminal": self.session.terminal, "text": PROGRESS_PROMPT}),
                         self.orcas["mac"].calls)
        self.clock.now += 1
        self.assertEqual(self.flags(), [])
        self.assertIn(("send_text", {"terminal": self.session.terminal, "text": PROGRESS_PROMPT}), self.orcas["mac"].calls)

    def test_a_parked_progress_prompt_for_one_coder_does_not_delay_anothers(self):
        self.start()
        self.tracking.rows.append(row(2, status="In Progress") | {"comments": []})
        second = LeaseSession("ctx_coder_2", "pane-coder-2", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_lease(2, "coder", repository=REPO, stage="Coding", session=second)
        self.assertEqual(self.flags(), [])
        self.clock.now += STUCK_SECONDS
        orca, parked, release = self.orcas["mac"], Event(), Event()
        self.addCleanup(release.set)
        original = orca.send_text

        def held(terminal, text):
            if terminal == self.session.terminal:
                parked.set()
                release.wait(10)
            return original(terminal, text)

        prompted = ("send_text", {"terminal": second.terminal, "text": PROGRESS_PROMPT})
        with patch.object(orca, "send_text", held):
            self.loop.check(0)
            self.assertTrue(parked.wait(5))
            deadline = monotonic() + 5
            while prompted not in orca.calls and monotonic() < deadline:
                sleep(0.02)
            self.assertIn(prompted, orca.calls)
            release.set()
            self.jobs.wait(5)
            self.jobs.wait(5)

    def test_a_progress_reset_while_the_prompt_is_queued_cancels_it(self):
        self.start()
        self.assertEqual(self.flags(), [])
        self.clock.now += STUCK_SECONDS
        orca, parked, release = self.orcas["mac"], Event(), Event()
        self.addCleanup(release.set)
        admit = self.loop._admit

        def held(project, lease, work, **options):
            if getattr(work, "__module__", "") == "fleet.loop.run.backstop":
                parked.set()
                if not release.wait(10):
                    raise AssertionError("the queued prompt was never released")
            return admit(project, lease, work, **options)

        prompted = ("send_text", {"terminal": self.session.terminal, "text": PROGRESS_PROMPT})
        with patch.object(self.loop, "_admit", held):
            self.loop.check(0)
            self.assertTrue(parked.wait(5))
            self.tracking.branch_heads["task/a"] = "b" * 40
            self.clock.now += 1
            self.loop.check(0)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                with open_project(self.project.database) as store:
                    if not store.backstop(1, "normal").get("progress_prompt_due"):
                        break
                sleep(0.02)
            release.set()
            self.jobs.wait(5)
            self.jobs.wait(5)
        self.assertNotIn(prompted, orca.calls)

    def test_a_legacy_null_fix_flag_can_fire(self):
        self.start()
        [lease] = self.leases()
        with open_project(self.project.database, clock=self.clock) as store:
            store.save_backstop(lease, {"head": "a" * 40, "flags": {"fix": None}, "escalations": 0})
        for sha in "abc":
            self.fix(sha, "normal")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])

    def test_hard_coder_stays_on_hard_and_flags_two_post_diagnosis_fixes(self):
        self.start("hard")
        self.orcas["mac"].titles["operator-pane"] = "Operator session"
        register(self.accounts, "operator-pane")
        self.comment("Escalation 1: tests keep failing")
        self.fix("a", "hard")
        self.comment("Diagnosis: round 1\nTier: top\n\nCause.")
        self.fix("b", "hard")
        with open_project(self.project.database, clock=self.clock) as store:
            store.raise_restarts(1, "coder", previously=0)
            store.replace_session(1, "coder", self.session)
        self.assertEqual(self.flags(), [])
        self.fix("c", "hard")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds", "stuck after advice: 2 rounds"])
        self.assertEqual(self.flags().count("stuck after advice: 2 rounds"), 1)
        first_requests = self.forwarded_requests()
        self.assertEqual(len(first_requests), 2)
        self.assertEqual(self.leases()[0].session, self.session)
        self.comment("Ruling: narrow the test")
        self.assertEqual(self.flags(), ["stuck: 3 FIX rounds"])
        self.comment("Ruling: address the review findings\nResets: FIX count")
        self.assertEqual(self.flags(), [])
        self.comment("Escalation 2: tests keep failing")
        self.comment("Diagnosis: round 2\nTier: top\n\nCause.")
        self.fix("d", "hard")
        self.fix("e", "hard")
        self.assertEqual(self.flags(), ["stuck after advice: 2 rounds"])
        requests = self.forwarded_requests()
        self.assertEqual(len(requests), 3)
        self.assertNotIn(requests[-1], first_requests)

    def test_a_new_red_head_keeps_the_after_advice_warning_on_the_first_refresh(self):
        self.start("hard")
        self.comment("Escalation 1: tests keep failing")
        self.comment("Diagnosis: round 1\nTier: top\n\nCause.")
        self.fix("b", "hard")
        self.fix("c", "hard")
        self.assertEqual(self.flags(), ["stuck after advice: 2 rounds"])
        head = "d" * 40
        self.tracking.branch_heads["task/a"] = head
        at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        self.tracking.workflow_runs = {1: {"path": ".github/workflows/ci.yml", "head_branch": "task/a",
                                          "head_sha": head, "created_at": at, "status": "completed",
                                          "conclusion": "failure"}}
        self.check()
        with open_project(self.project.database) as store:
            state = store.backstop(1, "hard")
        self.assertEqual(state["head"], head)
        self.assertEqual(state["flags"]["after-advice"]["reason"], "stuck after advice: 3 rounds")

    def test_a_green_branch_head_clears_earlier_red_ci_for_the_hard_backstop(self):
        self.start("hard")
        self.comment("Escalation 1: tests keep failing")
        self.comment("Diagnosis: round 1\nTier: top\n\nCause.")
        at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        run = {"path": ".github/workflows/ci.yml", "head_branch": "task/a", "created_at": at,
               "status": "completed", "conclusion": "failure"}
        self.tracking.workflow_runs = {
            1: run | {"run_number": 1, "head_sha": "b" * 40},
            2: run | {"run_number": 2, "head_sha": "c" * 40},
            3: run | {"run_number": 3, "head_sha": "a" * 40, "conclusion": "success"},
        }
        self.assertEqual(self.flags(), [])
        self.assertEqual(self.leases()[0].session, self.session)
