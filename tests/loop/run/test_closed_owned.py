from unittest.mock import Mock, patch

from fleet.github.checkout import GitTimeout
from fleet.loop.run.inputs import TrackingError
from fleet.orca import OrcaError
from fleet.store import DecisionsStore, open_project

from .support import MACHINE, REPO, LoopCase, quiet_pull, row


class ClosedOwnedTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.ticket = row(status="Done") | {"state": "closed", "pull_request": {"number": 9, "state": "MERGED"}}
        self.tracking.rows = []
        self.tracking.issue = Mock(return_value=self.ticket)
        self.tracking.fresh_issue = Mock(return_value=self.ticket)
        self.tracking.pull_requests["2"] = {"number": 2, "state": "closed", "merged_at": None}

    def record(self):
        with open_project(self.project.database) as store:
            store.record_owned(1, "pr", "", "2")
            store.record_owned(1, "remote_branch", "", "task/a")

    def kinds(self):
        with open_project(self.project.database) as store:
            return [item.kind for item in store.owned(1)]

    def issue_reads(self):
        return self.tracking.issue.call_count, self.tracking.fresh_issue.call_count

    def test_absent_resources_are_logged_once_and_leave_no_numbered_reads(self):
        self.record()
        with open_project(self.project.database) as store:
            store.record_owned(1, "worktree", "mac", "/gone", "task/a")
            store.record_owned(1, "terminal", "mac", "gone")
        orca = self.orcas["mac"]
        orca.call = Mock(side_effect=OrcaError("missing", "selector_not_found"))
        self.check()
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.issue_reads(), (1, 1))
        self.clock.now += 3600
        self.check()
        self.assertEqual(self.issue_reads(), (1, 1))
        for kind in ("worktree", "terminal", "pr", "remote_branch"):
            self.assertEqual(sum(f"forgot {kind} " in line for line in self.logs), 1)
        orca.call.assert_called_once_with("worktree", "show", "--worktree", "path:/gone")

    def test_idle_check_does_not_read_a_closed_ticket(self):
        self.tracking.rows = [self.ticket]
        self.check()
        self.assertEqual(self.issue_reads(), (0, 0))

    def test_surviving_branch_backs_off_and_raises_one_decision_until_gone(self):
        self.record()
        self.tracking.branch_heads["task/a"] = "a" * 40
        self.assert_branch_retry()

    def assert_branch_retry(self):
        decisions = DecisionsStore(self.accounts.path)
        self.check()
        self.assertEqual(self.kinds(), ["remote_branch"])
        for attempt in (1, 2, 3, 4):
            self.clock.now += 899
            self.check()
            self.assertEqual(self.issue_reads(), (attempt, attempt))
            if attempt < 3:
                self.assertEqual(decisions.list_decisions(), [])
            else:
                [decision] = decisions.list_decisions()
                self.assertIn("remote_branch task/a", decision.subject)
                if attempt == 3:
                    first = decision.message_id
                else:
                    self.assertEqual(decision.message_id, first)
                    self.tracking.branch_heads.clear()
            self.clock.now += 1
            self.check()
        self.assertEqual(self.kinds(), [])
        self.check()
        self.assertEqual(decisions.list_decisions(), [])
        self.assertEqual(self.issue_reads(), (5, 5))

    def test_missing_pull_and_unreachable_host_are_not_absence_proof(self):
        self.record()
        self.tracking.pull_requests.clear()
        with open_project(self.project.database) as store:
            store.record_owned(1, "worktree", "offline", "/keep", "task/a")
        self.check()
        self.clock.now += 300
        self.check()
        self.assertEqual(self.issue_reads(), (1, 1))
        self.assertEqual(self.kinds(), ["pr", "worktree"])
        self.tracking.pull_requests["2"] = {"number": 2, "state": "closed"}
        self.clock.now += 600
        self.check()
        self.assertEqual(self.kinds(), ["worktree"])

    def test_a_linked_batch_never_authorizes_removing_surviving_task_resources(self):
        self.record()
        with open_project(self.project.database) as store:
            store.record_owned(1, "terminal", "mac", "live")
            store.record_owned(1, "worktree", "mac", "/keep", "task/a")
        orca = self.orcas["mac"]
        orca.titles["live"] = "active"
        orca.call = Mock(return_value={"worktree": {"path": "/keep"}})
        for _ in range(2):
            self.check()
            self.assertEqual(self.kinds(), ["terminal", "worktree"])
            self.clock.now += 900
        self.assertEqual(self.issue_reads(), (2, 2))
        self.assertEqual([call.args[:2] for call in orca.call.call_args_list], [("worktree", "show")] * 2)
        self.assertNotIn("close_terminal", [name for name, _ in orca.calls])

    def test_archived_registered_pull_uses_only_matching_fresh_closure(self):
        self.record()
        self.tracking.pull_requests.clear()
        link = {"number": 2, "state": "CLOSED", "repository": {"nameWithOwner": REPO.upper()}}
        self.ticket["pull_requests"] = [dict(link, number=9), dict(link, repository={"nameWithOwner": "other/repo"})]
        self.check()
        self.assertEqual(self.kinds(), ["pr"])
        self.ticket["pull_requests"].append(link)
        self.clock.now += 900
        self.check()
        self.assertEqual(self.kinds(), [])
        self.clock.now += 900
        self.check()
        self.assertEqual(self.issue_reads(), (2, 2))
        self.assertEqual(sum("forgot pr 2" in line for line in self.logs), 1)

    def test_sampled_open_pull_wins_over_a_closed_issue_link(self):
        self.record()
        self.tracking.pull_requests["2"]["state"] = "open"
        self.ticket["pull_requests"] = [{"number": 2, "state": "CLOSED", "repository": {"nameWithOwner": REPO}}]
        self.check()
        self.assertIn("pr", self.kinds())

    def test_branch_only_outside_the_issue_sample_is_forgotten_once(self):
        with open_project(self.project.database) as store:
            store.record_owned(1, "remote_branch", "", "task/a")
        self.ticket["pull_request"] = None
        self.check()
        self.assertEqual(self.kinds(), [])
        self.clock.now += 900
        self.check()
        self.assertEqual(self.issue_reads(), (1, 1))
        self.assertEqual(sum("forgot remote_branch task/a" in line for line in self.logs), 1)

    def test_branch_only_with_a_different_batch_head_backs_off_until_absent(self):
        with open_project(self.project.database) as store:
            store.record_owned(1, "remote_branch", "", "task/a")
        self.ticket["pull_request"]["head"] = {"ref": "task/batch", "sha": "b" * 40, "repo": {"full_name": REPO}}
        self.tracking.rows = [self.ticket]
        self.tracking.branch_heads["task/a"] = "a" * 40
        self.assert_branch_retry()

    def linked_worktree(self, state):
        with open_project(self.project.database) as store:
            store.record_owned(1, "worktree", "mac", "/task", "task/a")
        head = {"ref": "task/a", "sha": "a" * 40, "repo": {"full_name": REPO}}
        self.ticket["pull_request"].update(state=state, head=head)
        orca = self.orcas["mac"]
        orca.worktrees["task/a"] = "/task"
        orca.call = Mock(return_value={"worktree": {"projectId": f"github:{REPO}", "branch": "task/a",
                                                     "head": head["sha"]}})
        return orca

    def assert_worktree_retry(self, orca):
        self.clock.now += 899
        self.check()
        self.assertEqual(self.issue_reads(), (1, 1))
        self.assertEqual(self.kinds(), ["worktree"])
        self.assertEqual(orca.worktrees, {"task/a": "/task"})
        self.clock.now += 1
        self.check()
        self.assertEqual(self.issue_reads(), (2, 2))
        self.assertEqual(self.kinds(), [])
        self.assertEqual(orca.worktrees, {})

    def test_matching_merge_retries_after_restart_without_a_registered_pr(self):
        orca = self.linked_worktree("MERGED")
        orca.fail_next("remove_unlaunched_worktree")
        self.check()
        self.assertIn(("remove_unlaunched_worktree", {"path": "/task"}), orca.calls)
        self.loop._closed_pending.clear()
        self.assert_worktree_retry(orca)

    def test_linked_task_pr_can_merge_between_cleanup_attempts(self):
        orca = self.linked_worktree("OPEN")
        self.check()
        self.assertNotIn("remove_unlaunched_worktree", [name for name, _ in orca.calls])
        self.ticket["pull_request"]["state"] = "MERGED"
        self.assert_worktree_retry(orca)

    def test_finished_pr_alone_needs_no_head_or_removal_proof(self):
        self.tracking.pull_requests.clear()
        self.ticket["pull_requests"] = [
            {"number": n, "state": state, "repository": {"nameWithOwner": REPO}}
            for n, state in enumerate(("closed", "CLOSED", "merged", "MERGED"), 1)
        ]
        with open_project(self.project.database) as store:
            for n in range(1, 5):
                store.record_owned(1, "pr", "", str(n))
        self.check()
        self.assertEqual(self.kinds(), [])
        self.assertEqual(sum("forgot pr " in line for line in self.logs), 4)

    def test_missing_local_ref_is_forgotten_once_but_a_failed_read_is_retried(self):
        self.ticket["pull_request"] = None
        with open_project(self.project.database) as store:
            store.own_worktree(1, "mac", "/gone", "task/a")
        self.orcas["mac"].call = Mock(side_effect=OrcaError("missing", "selector_not_found"))
        with patch("fleet.finish.owned.git", side_effect=[(128, "read failed"), (1, "")]) as git:
            self.check()
            self.assertEqual(self.kinds(), ["local_branch"])
            self.clock.now += 900
            self.check()
            self.assertEqual(self.kinds(), [])
            self.assertEqual(git.call_args.args[-4:], ("rev-parse", "--verify", "--quiet", "refs/heads/task/a"))
        for kind in ("worktree", "local_branch"):
            self.assertEqual(sum(f"forgot {kind} " in line for line in self.logs), 1)

    def test_cleanup_decision_explains_a_refusal_and_its_dependents(self):
        self.linked_worktree("MERGED")
        with open_project(self.project.database) as store:
            store.record_owned(1, "terminal", "mac", "busy")
        with patch("fleet.loop.run.ownership.guarded_close", side_effect=OrcaError("worker identity has a competing claim")):
            for _ in range(4):
                self.check()
                self.clock.now += 900
        [decision] = DecisionsStore(self.accounts.path).list_decisions()
        self.assertIn("terminal on mac: worker identity has a competing claim", decision.subject)
        self.assertIn("worktree on mac: terminal cleanup refused", decision.subject)
        self.assertNotIn("unavailable", decision.subject)

    def test_not_planned_unlanded_work_does_not_page_but_a_failed_probe_does(self):
        self.ticket.update(state_reason="not_planned", pull_request=None)
        with open_project(self.project.database) as store:
            store.own_worktree(1, "mac", "/task", "task/a")
            store.record_owned(1, "remote_branch", "", "task/a")
        self.tracking.branch_heads["task/a"] = "b" * 40
        self.orcas["mac"].call = Mock(return_value={"worktree": {"branch": "task/a", "head": "b" * 40}})
        decisions = DecisionsStore(self.accounts.path)
        with patch("fleet.finish.owned.git", side_effect=lambda *args: (0, "2" if "rev-list" in args else "b" * 40)):
            for _ in range(5):
                self.check()
                self.clock.now += 900
                self.assertEqual(decisions.list_decisions(), [])
            self.assertEqual(self.kinds(), ["worktree", "local_branch", "remote_branch"])
            self.orcas["mac"].call.side_effect = OrcaError("worktree listing failed")
            self.check()
            self.check()
        [decision] = decisions.list_decisions()
        self.assertIn("worktree listing failed", decision.subject)
        self.assertNotIn("local_branch", decision.subject)

    def test_sampled_merged_pr_without_a_head_only_retires_the_pr(self):
        self.tracking.pull_requests["2"] = {"number": 2, "state": "MERGED"}
        with open_project(self.project.database) as store:
            store.record_owned(1, "pr", "", "2")
        self.check()
        self.assertEqual(self.kinds(), [])
        self.assertEqual(sum("forgot pr 2" in line for line in self.logs), 1)

    def test_cleanup_decision_drops_resolved_resources_while_another_is_still_waiting(self):
        self.record()
        self.tracking.pull_requests.clear()
        self.tracking.branch_heads["task/a"] = "a" * 40
        decisions = DecisionsStore(self.accounts.path)
        for _ in range(3):
            self.check()
            self.clock.now += 900
        self.tracking.pull_requests["2"] = {"number": 2, "state": "closed"}
        self.check()
        [before] = decisions.list_decisions()
        self.assertIn("pr 2: pull request closure unconfirmed", before.subject)
        self.check()
        [after] = decisions.list_decisions()
        self.assertNotIn("pr 2", after.subject)
        self.assertIn("remote_branch task/a: no matching merge proof", after.subject)

    def decision_after_retries(self):
        for _ in range(4):
            self.check()
            self.clock.now += 900
        [decision] = DecisionsStore(self.accounts.path).list_decisions()
        return decision

    def test_hostless_advisor_checkout_is_probed_on_the_loop_host(self):
        self.ticket.update(state_reason="not_planned", pull_request=None)
        checkout = self.dir / "advisor"
        checkout.mkdir()
        with open_project(self.project.database) as store:
            store.record_owned(1, "advisor", "", str(self.dir / "missing"))
            store.record_owned(1, "advisor", "", str(checkout))
        decision = self.decision_after_retries()
        self.assertEqual(self.kinds(), ["advisor"])
        self.assertEqual(sum("forgot advisor" in line for line in self.logs), 1)
        self.assertIn("advisor on loop host: checkout still exists", decision.subject)
        self.assertNotIn("unavailable", decision.subject)
        self.assertTrue(checkout.is_dir())

    def test_parked_coder_blocks_cleanup_when_its_host_is_unavailable(self):
        self.ticket["pull_request"] = None
        owner = dict(issue=1, dispatch="old", terminal="parked", host="offline", account="acct",
                     route="codex/sol/medium", tier="normal")
        with open_project(self.project.database) as store:
            store.record_owned(1, "terminal", "offline", "parked")
            store.record_owned(1, "remote_branch", "", "task/a")
            with store._transaction(immediate=True):
                store.park_coder(owner, self.clock.now, 1)
        decision = self.decision_after_retries()
        self.assertIn("terminal on offline: parked coder host offline is unavailable", decision.subject)
        self.assertIn("remote_branch task/a: parked coder host offline is unavailable", decision.subject)

    def test_tracking_failure_before_removal_explains_all_remaining_resources(self):
        self.linked_worktree("MERGED")
        with open_project(self.project.database) as store:
            store.record_owned(1, "local_branch", "mac", "task/a")
        self.tracking.pulls = Mock(side_effect=TrackingError("pull sample unavailable"))
        decision = self.decision_after_retries()
        self.assertIn("worktree on mac: pull sample unavailable", decision.subject)
        self.assertIn("local_branch task/a: pull sample unavailable", decision.subject)

    def test_failure_reading_merged_head_after_receipt_is_actionable(self):
        self.linked_worktree("MERGED")
        self.tracking.pulls = Mock(side_effect=[{}, TrackingError("head lookup failed")] * 4)
        decision = self.decision_after_retries()
        self.assertIn("worktree on mac: head lookup failed", decision.subject)

    def test_git_timeout_keeps_the_local_ref_and_probes_the_next_resource(self):
        self.ticket["pull_request"] = None
        with open_project(self.project.database) as store:
            store.record_owned(1, "local_branch", "mac", "task/a")
            store.record_owned(1, "terminal", "mac", "gone")
        with patch("fleet.finish.owned.git", side_effect=GitTimeout(["git", "rev-parse"], 30)):
            decision = self.decision_after_retries()
        self.assertEqual(self.kinds(), ["local_branch"])
        self.assertIn("local_branch task/a: git rev-parse timed out", decision.subject)
        self.assertEqual(sum("forgot terminal" in line for line in self.logs), 1)

    def test_remote_removal_timeout_explains_the_branch_and_retained_receipt(self):
        self.linked_worktree("MERGED")
        self.tracking.pull_requests["9"] = self.ticket["pull_request"]
        with open_project(self.project.database) as store:
            store.record_owned(1, "remote_branch", "", "task/a")
            store.record_owned(1, "pr", "", "9")
        with patch("fleet.finish.owned._credentials", return_value=()), patch(
            "fleet.finish.owned.git", side_effect=GitTimeout(["git", "ls-remote"], 30)
        ):
            decision = self.decision_after_retries()
        self.assertEqual(self.kinds(), ["remote_branch", "pr"])
        self.assertIn("remote_branch task/a: git ls-remote timed out", decision.subject)
        self.assertIn("pr 9: merge proof needed until cleanup finishes", decision.subject)

    def test_unexpected_failure_after_counting_an_attempt_is_actionable(self):
        self.record()
        self.tracking.pulls = Mock(side_effect=ValueError("malformed pull sample"))
        decision = self.decision_after_retries()
        self.assertIn("pr 2: malformed pull sample", decision.subject)
        self.assertIn("remote_branch task/a: malformed pull sample", decision.subject)

    def test_not_planned_remote_branch_fetches_the_missing_commit_without_updating_refs(self):
        head = "a" * 40
        self.ticket.update(state_reason="not_planned", pull_request=None)
        self.tracking.branch_heads["task/a"] = head
        with open_project(self.project.database) as store:
            store.record_owned(1, "remote_branch", "", "task/a")
        with patch("fleet.finish.owned.git", side_effect=[(128, "missing object"), *[(0, "2")] * 4]), patch(
            "fleet.github.checkout.git", side_effect=[(128, ""), (0, "")]
        ) as git:
            for _ in range(4):
                self.check()
                self.clock.now += 900
        self.assertEqual(git.call_args_list[0].args[-3:], ("cat-file", "-e", f"{head}^{{commit}}"))
        self.assertEqual(
            git.call_args.args[-6:],
            ("fetch", "--no-write-fetch-head", "--no-tags", "--refmap=", "origin", head),
        )
        self.assertEqual(self.kinds(), ["remote_branch"])
        self.assertEqual(DecisionsStore(self.accounts.path).list_decisions(), [])

    def test_restart_preserves_cleanup_decision_until_the_next_probe(self):
        self.ticket["pull_request"] = None
        self.tracking.branch_heads["task/a"] = "a" * 40
        with open_project(self.project.database) as store:
            store.record_owned(1, "remote_branch", "", "task/a")
        before = self.decision_after_retries()
        self.loop = type(self.loop)(
            [self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet",
            clock=self.clock, jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=quiet_pull,
        )
        self.clock.now -= 899
        self.check()
        decisions = DecisionsStore(self.accounts.path)
        self.assertEqual(decisions.list_decisions(), [before])
        self.assertEqual(self.issue_reads(), (4, 4))

        self.ticket["state_reason"] = "not_planned"
        self.clock.now += 899
        with patch("fleet.finish.owned.git", return_value=(0, "2")):
            self.check()
            self.check()
        self.assertEqual(decisions.list_decisions(), [])
        self.assertEqual(self.kinds(), ["remote_branch"])
