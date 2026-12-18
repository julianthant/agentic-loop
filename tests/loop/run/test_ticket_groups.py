from types import SimpleNamespace
from unittest.mock import Mock, patch

from fleet.cli.done_scope import commit_problem
from fleet.cli.start import Refused, start
from fleet.execution import apply_selection, digest, edit
from fleet.github.branches import numbered_branch
from fleet.loop.decide import decide
from fleet.loop.run import landing, metadata
from fleet.loop.run.dispatch import NewWorktree
from fleet.orca import OrcaError
from fleet.loop.run.briefs import progress_path, reviewer_brief, ticket_lines
from fleet.loop.run.inputs import TrackingError, fresh_coder_info, read_ticket
from fleet.loop.run.ticket_groups import attach_plans, check_members, verify_group
from fleet.store import LeaseExists, StoreError, execution, open_project, ticket_groups
from fleet.ticket_plan import identity
from tests.test_ticket_plan import draft, feature, issue, link

from .support import LoopCase, REPO


def group():
    rows = [feature(), issue(11, "[Auth] Add field", batch="verify", milestone=None, body="Owned paths: db/**"),
            issue(12, "[Auth] Send mail", batch="verify", body="Owned paths: mail/**")]
    rows[0]["sub_issues"] = [link(11), link(12)]
    for row in rows:
        for ref in row["sub_issues"] or [row["parent"]]:
            ref["repository"]["nameWithOwner"] = REPO
    return {row["number"]: row for row in rows}


class TicketDispatchTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.rows = group()
        attach_plans(REPO, self.rows)
        self.plan = self.rows[11]["planned"]
        self.tracking.rows = list(self.rows.values())

    def test_one_worker_and_worktree_for_two_issues_even_after_another_tick(self):
        with open_project(self.project.database) as store:
            self.assertTrue(execution.update(store, 0, "running", [(11, digest(self.plan), True, 0)]))
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.issue, 11)
        with open_project(self.project.database) as store:
            pins = ticket_groups.assignments(store)
            self.assertEqual(pins, {11: self.plan, 12: self.plan})
            with self.assertRaises(LeaseExists):
                store.open_lease(12, "coder", repository=REPO, stage="Coding", session=lease.session)
            with self.assertRaises(StoreError):
                ticket_groups.reserve(store, self.plan | {"issues": [12, 13]})
        fresh = group()
        fresh[12]["labels"] = []
        for number, plan in pins.items():
            fresh[number]["assignment"] = plan
        attach_plans(REPO, fresh)
        self.assertEqual(fresh[11]["fleet_ticket"]["issues"], [11, 12])
        self.assertEqual(fresh[11]["fleet_ticket"]["status"], "check")
        self.assertEqual(read_ticket(fresh[11])[1].branch, "feat/10-11-12-verify")
        self.tracking.rows = list(fresh.values())
        self.check()
        self.assertEqual([lease.issue for lease in self.leases()], [11])
        self.assertEqual(list(self.orcas["mac"].worktrees), ["feat/10-11-12-verify"])
        [brief] = [fields["brief"] for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertIn("Title: " + self.plan["pr_title"], brief)
        self.assertIn("Closes #11\nCloses #12", brief)
        self.assertIn("#11, #12", reviewer_brief(REPO, 11, "a" * 40, self.plan))
        for message in self.plan["commits"]:
            self.assertIn(message, brief)

    def test_manual_start_cannot_split_a_group_even_with_force(self):
        with self.assertRaisesRegex(Refused, "shared ticket on #11"):
            start(self.loop_controls(), 12, force=True)
        self.assertEqual(self.leases(), [])

    def loop_controls(self):
        return SimpleNamespace(project=self.project, tracking=self.tracking, machine=self.loop.machine)

    def test_stale_plans_holds_and_open_blockers_never_fall_back_to_separate_workers(self):
        for stale, change in ((True, {}), (False, {"blocked_by": [link(42)]}),
                              (False, {"card": {"status": {"name": "Held"}}}),
                              (False, {"pull_requests": [link(77)]})):
            with self.subTest(change=change):
                rows = group()
                rows[12].update(change)
                attach_plans(REPO, rows, stale=stale)
                self.assertEqual(decide([read_ticket(row)[0] for row in rows.values()], [], 0), [])

    def test_latest_member_and_parent_are_checked_after_planning_before_launch(self):
        _, info = read_ticket(self.rows[11])
        for number, change in ((12, {"labels": []}), (12, {"blocked_by": [link(7)]}),
                               (10, {"blocked_by_stale": True}), (12, {"body": "Kind: ui"})):
            rows = group()
            rows[number].update(change)
            with self.subTest(change=change), patch.object(self.tracking, "start_issue", side_effect=lambda repo, n: rows[n]):
                with self.assertRaises(TrackingError):
                    fresh_coder_info(self.tracking, self.project, info, starting=True)

    def test_single_child_inherits_milestone_and_legacy_branch_is_preserved(self):
        rows = group()
        rows[11]["labels"] = []
        rows[12].update(labels=[], body="Branch: task/declared")
        attach_plans(REPO, rows)
        first, second = [read_ticket(rows[n]) for n in (11, 12)]
        self.assertEqual([a.issue for a in decide([first[0], second[0]], [], 0)], [11, 12])
        self.assertEqual(first[1].branch, "feat/11-add-field")
        self.assertEqual(second[1].branch, "task/declared")
        self.assertIsNone(second[1].plan)

    def test_standalone_is_rechecked_without_looking_up_a_null_feature(self):
        row = issue(21, "[Auth] End session", parent=None, type={"name": "Task"})
        attach_plans(REPO, {21: row})
        plan = row["planned"]
        self.assertIsNone(plan["feature"])
        self.assertNotIn("#None", " ".join(ticket_lines(plan)))
        self.tracking.rows = [row]
        with patch.object(self.tracking, "start_issue") as read:
            verify_group(self.tracking, REPO, row, plan, starting=True)
            read.assert_not_called()
        verify_group(self.tracking, REPO, row, plan)
        for change in ({"parent": link(10)}, {"labels": [{"name": "later"}]}, {"blocked_by": [link(8)]}):
            with self.subTest(change=change), self.assertRaises(TrackingError):
                verify_group(self.tracking, REPO, row | change, plan, starting=True)

    def selected_draft(self):
        pull = draft(REPO)
        row = issue(24, "[Auth] Edit session", parent=None, type={"name": "Task"}, body="Branch: task/auth/token",
                    pull_requests=[link(56, repository=REPO)], pull_request=pull)
        attach_plans(REPO, {24: row})
        with open_project(self.project.database) as store:
            signature = digest(identity(row["fleet_ticket"]))
            self.assertTrue(execution.update(store, 0, "running", [(24, signature, True, 0)]))
            apply_selection([row], execution.snapshot(store))
        self.assertEqual(row["fleet_ticket"]["rank"], 1)
        self.tracking.branch_heads[pull["head"]["ref"]] = pull["head"]["sha"]
        self.tracking.rows = [row]
        return row

    def test_selected_draft_starts_once_on_the_existing_branch(self):
        self.selected_draft()
        self.check()
        self.check()
        self.assertEqual([lease.issue for lease in self.leases()], [24])
        bases = [args["base"] for name, args in self.orcas["mac"].calls if name == "ensure_worktree"]
        self.assertEqual(bases, ["origin/task/auth/token"])

    def test_selected_draft_rechecks_the_pull_and_checkout_before_launch(self):
        row = self.selected_draft()
        pull = row["pull_request"]
        info = read_ticket(row)[1]
        for change in ({"draft": False}, {"base": pull["base"] | {"ref": "other"}},
                       {"head": pull["head"] | {"sha": "2" * 40}}):
            self.tracking.rows = [row | {"pull_request": pull | change}]
            with self.subTest(change=change), self.assertRaises(TrackingError):
                fresh_coder_info(self.tracking, self.project, info, starting=True)
        self.tracking.rows = [row]
        with patch.dict(self.tracking.branch_heads, {info.branch: "2" * 40}), self.assertRaises(TrackingError):
            fresh_coder_info(self.tracking, self.project, info, starting=True)
        with patch("fleet.loop.run.actions.worktree_head", return_value="2" * 40) as read:
            self.check()
        read.assert_called_once()
        self.assertEqual((self.leases(), self.orcas["mac"].workers), ([], []))

    def test_legacy_standalone_keeps_the_declared_branch_and_activation_gate(self):
        row = issue(24, "[Auth] Edit session", parent=None, type={"name": "Task"}, body="Branch: task/session/edit")
        attach_plans(REPO, {24: row})
        self.assertEqual(row["fleet_ticket"]["branch"], "task/session/edit")
        self.assertNotIn("planned", row)
        row["fleet_ticket"]["selected"] = True
        info = read_ticket(row)[1]
        self.tracking.rows = [row]
        fresh_coder_info(self.tracking, self.project, info, starting=True)
        for change in ({"labels": [{"name": "held"}]}, {"blocked_by": [link(8)]}, {"body": "Branch: task/session/change"}):
            self.tracking.rows = [row | change]
            with self.subTest(change=change), self.assertRaises(TrackingError):
                fresh_coder_info(self.tracking, self.project, info, starting=True)
        apply_selection([row], (0, "paused", {}))
        self.assertEqual(decide([read_ticket(row)[0]], [], 0), [])

    def test_claim_released_only_when_its_last_resource_is_retired(self):
        with open_project(self.project.database) as store:
            ticket_groups.reserve(store, self.plan)
            ticket_groups.reserve(store, self.plan)
            store.record_owned(11, "pr", "", "44")
            ticket_groups.cancel_unused(store, 11)
            self.assertIn(12, ticket_groups.assignments(store))
            store.forget_owned(store.owned(11)[0])
            self.assertEqual(ticket_groups.assignments(store), {})

    def test_group_uses_combined_scope_and_rejects_incompatible_grants(self):
        members = self.tracking.rows[1:]
        self.assertEqual(check_members(members), ["db/**", "mail/**"])
        for body in ("Tier: hard", "Gate: sign-off", "Owned paths: none", "Kind: ui", ""):
            with self.subTest(body=body), self.assertRaises(TrackingError):
                check_members([members[0], members[1] | {"body": body}])

    def test_commit_subjects_use_child_ids_and_leave_closing_to_the_pr(self):
        for subject, ok in (("feat(db): add field (#11)", True), ("test(auth): verify mail (#12)", True),
                            ("feat(auth): work (#10)", False), ("fix stuff", False),
                            ("fix(auth): mail (#12)\n\nFixes #10", False)):
            with self.subTest(subject=subject), patch("fleet.cli.done_scope.git", return_value=(0, subject + "\0")):
                self.assertEqual(commit_problem(self.dir, "main", "a" * 40, self.plan) is None, ok)
        self.assertTrue(numbered_branch(self.plan["branch"]))
        for branch in ("feat/foo", "feat/1-../main", "fix/22", "unknown/11-field"):
            self.assertFalse(numbered_branch(branch))

    def test_landing_creates_one_pr_reuses_it_and_checks_siblings_again(self):
        store = self.enterContext(open_project(self.project.database))
        plans = apply_selection(self.rows.values(), execution.snapshot(store))
        self.assertEqual(list(plans), [11])
        self.assertFalse(plans[11]["selected"])
        changes = edit(plans, {"revision": "sample", "scope": "feature", "number": 10, "selected": True})
        self.assertTrue(execution.update(store, 0, "running", changes))
        self.rows = group()
        attach_plans(REPO, self.rows)
        apply_selection(self.rows.values(), execution.snapshot(store))
        self.tracking.rows = list(self.rows.values())
        self.check()
        self.assertEqual([lease.issue for lease in self.leases()], [11])
        self.assertEqual(list(self.orcas["mac"].worktrees), ["feat/10-11-12-verify"])
        pins = ticket_groups.assignments(store)
        self.assertEqual(pins, {11: self.plan, 12: self.plan})
        for number, plan in pins.items():
            self.rows[number]["assignment"] = plan
        row = self.rows[11]
        _, info = read_ticket(row)
        path = progress_path(self.project.root, 11).with_name("pr-body.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Title: A draft\n\n## Summary\nProof.\n\nCloses #11\nCloses #11\n")
        state = SimpleNamespace(key=(REPO, 11), issue=11, host=self.loop.local_host, worktree=str(self.dir),
                                head_sha="a" * 40, failure=None, blocked=None, updated_at=self.clock.now)
        pulls = Mock()
        pulls.find.return_value = None
        pulls.create.return_value = {"number": 71}

        def advance():
            landing.check_landing(self.loop, self.project, state, store, Mock(), pulls, state.head_sha, row, info)

        advance()
        title = "feat(auth): implement email verification (#10)"
        body = "## Summary\nProof.\n\n## Resolved Issues\nCloses #11\nCloses #12"
        pulls.create.assert_called_once_with(title, body)
        with self.assertRaisesRegex(TrackingError, "original pull request"):
            advance()
        pulls.find.return_value = {"number": 71, "headRefOid": state.head_sha, "title": title, "body": body,
                                   "autoMergeRequest": None}
        with patch("fleet.loop.run.landing_tracking.landing_runs", return_value=("ci.yml", [], None)):
            advance()
        pulls.create.assert_called_once()
        pulls.rewrite.assert_not_called()
        self.rows[12]["blocked_by"] = [link(42)]
        with self.assertRaises(TrackingError):
            advance()
        pulls.enable.assert_not_called()

    def test_no_foreign_closing_references_or_competing_pulls(self):
        for line in ("Closes #10", "Fixes org/app#50", "Resolves: https://example.org/issues/42"):
            with self.subTest(line=line), self.assertRaises(TrackingError):
                metadata.parse_body(11, "Title: Good\n" + line, self.plan)
        self.rows[12]["pull_requests"] = [link(77, repository=REPO)]
        with self.assertRaises(TrackingError):
            verify_group(self.tracking, REPO, self.rows[11], self.plan, pull=71)

    def test_new_same_label_sibling_invalidates_frozen_group_before_start_and_resume(self):
        rows = group()
        rows[13] = issue(13, "[Auth] Verify mail", batch="verify", body="Owned paths: tests/**")
        rows[13]["parent"] = link(10, repository=REPO)
        rows[10]["sub_issues"].append(link(13, repository=REPO))
        self.tracking.rows = list(rows.values())
        for starting in (True, False):
            with self.subTest(starting=starting), self.assertRaises(TrackingError):
                verify_group(self.tracking, REPO, rows[11], self.plan, starting=starting)

    def test_independent_sibling_does_not_invalidate_frozen_group(self):
        rows = group()
        rows[13] = issue(13, "[Auth] Build page", body="Owned paths: web/**")
        rows[13]["parent"] = link(10, repository=REPO)
        rows[10]["sub_issues"].append(link(13, repository=REPO))
        self.tracking.rows = list(rows.values())
        self.assertEqual(verify_group(self.tracking, REPO, rows[11], self.plan), ["db/**", "mail/**"])

    def test_private_sibling_resources_exclude_group_reservation_and_vice_versa(self):
        with open_project(self.project.database) as store:
            store.record_owned(12, "worktree", "mac", "private-worktree")
            with self.assertRaises(StoreError):
                ticket_groups.reserve(store, self.plan)
            store.forget_owned(store.owned(12)[0])
            ticket_groups.reserve(store, self.plan)
            with self.assertRaises(LeaseExists):
                store.record_owned(12, "worktree", "mac", "another-worktree")

    def test_failed_creation_releases_pin_only_before_any_worktree_is_created(self):
        for created in (False, True):
            def create(on_create, on_receipt):
                if created:
                    on_create("private-worktree")
                raise OrcaError("allocation receipt unavailable")
            tree = NewWorktree(create, self.project.database, 11, "mac", plan=self.plan)
            with self.subTest(created=created), self.assertRaises(OrcaError):
                tree.resolve()
            with open_project(self.project.database) as store:
                self.assertEqual(bool(ticket_groups.assignments(store)), created)
                ticket_groups.cancel_unused(store, 11)

    def test_internal_external_and_stale_dependencies_remain_visible(self):
        for refs, stale, expected in (([link(12, repository=REPO)], False, (12,)),
                                      ([link(12, repository="other/project")], False, (12,)),
                                      ([link(12, repository=REPO)], True, (12,))):
            row = self.rows[11] | {"blocked_by": refs, "blocked_by_stale": stale}
            with self.subTest(refs=refs, stale=stale):
                self.assertEqual(read_ticket(row)[0].open_blockers, expected)
