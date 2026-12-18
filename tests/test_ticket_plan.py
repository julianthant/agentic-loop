from unittest import TestCase

from fleet.ticket_plan import plan_tickets

REPO = "sample/console"


def link(number, state="OPEN", repository=REPO):
    return {"number": number, "state": state, "repository": {"nameWithOwner": repository}}


def issue(number, title, *, parent=10, batch=None, **fields):
    return {"number": number, "title": title, "state": "open",
            "type": {"name": "Task" if parent else "Feature"},
            "milestone": {"number": 1, "title": "v1.2 - Authentication", "state": "open"},
            "parent": link(parent) if parent else None, "sub_issues": [], "blocked_by": [],
            "pull_requests": [], "labels": [{"name": "fleet:batch:" + batch}] if batch else [],
            "card": {"status": {"name": "Todo"}}} | fields


def feature():
    return issue(10, "[Auth] Implement email verification", parent=None, sub_issues=[link(11), link(12), link(13)])


def draft(repo=REPO, branch="task/auth/token"):
    source = {"full_name": repo}
    return {"number": 56, "draft": True, "state": "open", "base": {"repo": source, "ref": "main"},
            "head": {"repo": source, "ref": branch, "sha": "1" * 40}}


class TicketPlanTest(TestCase):
    def test_native_children_get_one_ticket_each_and_inherit_the_milestone(self):
        rows = [feature(), issue(11, "[DB] Add verified_at column", milestone=None),
                issue(12, "[Auth] Fix token expiry", type={"name": "Bug"}),
                issue(13, "[Auth] Closed", state="closed")]
        tickets = plan_tickets(REPO, rows)
        self.assertEqual([t["issues"] for t in tickets], [[11], [12]])
        first, second = tickets
        self.assertEqual((first["milestone"], first["feature"], first["status"]), (1, 10, "ready"))
        self.assertEqual(first["branch"], "feat/11-add-verified-at-column")
        self.assertEqual(first["pr_title"], "feat(db): add verified_at column (#11)")
        self.assertTrue(first["pr_body"].endswith("Closes #11"))
        self.assertEqual(second["branch"], "fix/12-fix-token-expiry")
        self.assertEqual(plan_tickets(REPO, list(reversed(rows))), tickets)

    def test_standalone_has_its_own_identity_without_inventing_a_parent(self):
        row = issue(17, "[Auth] Restore sessions", parent=None, type={"name": "Bug"})
        [ticket] = plan_tickets(REPO, [row])
        self.assertEqual((ticket["feature"], ticket["issues"], ticket["status"]), (None, [17], "ready"))
        self.assertEqual(ticket["branch"], "fix/17-restore-sessions")
        self.assertIn("Closes #17", ticket["pr_body"])
        self.assertNotIn("under #", ticket["pr_body"])
        for change, status in (({"labels": [{"name": "later"}]}, "held"),
                               ({"blocked_by": [link(19)]}, "blocked"),
                               ({"milestone": None}, "check"),
                               ({"sub_issues": [link(20)]}, "check"),
                               ({"contract": {"findings": [{"field": "Standalone"}]}}, "check"),
                               ({"labels": [{"name": "fleet:batch:example"}]}, "check")):
            with self.subTest(change=change):
                self.assertEqual(plan_tickets(REPO, [row | change])[0]["status"], status)
        del row["parent"]
        self.assertEqual(plan_tickets(REPO, [row])[0]["status"], "check")

    def test_batch_has_one_pr_and_keeps_commit_references_granular(self):
        rows = [feature(), issue(13, "[Auth] Add endpoint tests", batch="email-verification", labels=[
            {"name": "fleet:batch:email-verification"}, {"name": "test"}]),
            issue(11, "[DB] Add verified_at column", batch="email-verification"),
            issue(12, "[Auth] Build token service", batch="email-verification")]
        [ticket] = plan_tickets(REPO, rows)
        self.assertEqual(ticket["issues"], [11, 12, 13])
        self.assertEqual(ticket["branch"], "feat/10-11-12-13-email-verification")
        self.assertEqual(ticket["pr_title"], "feat(auth): implement email verification (#10)")
        self.assertEqual(ticket["commits"][-1], "test(auth): add endpoint tests (#13)")
        self.assertEqual(ticket["pr_body"].split("## Resolved Issues\n")[1],
                         "Closes #11\nCloses #12\nCloses #13")
        self.assertNotIn("Closes #10", ticket["pr_body"])

    def test_blockers_on_members_and_parent_are_shared_and_repo_qualified(self):
        parent = feature() | {"blocked_by": [link(90), link(91, "CLOSED")]}
        rows = [parent, issue(11, "[Auth] Add token", batch="sign-in"),
                issue(12, "[Auth] Send mail", batch="sign-in", blocked_by=[link(90), link(11, repository="sample/api")])]
        [ticket] = plan_tickets(REPO, rows)
        self.assertEqual(ticket["status"], "blocked")
        self.assertCountEqual(ticket["blockers"], ["#90", "sample/api#11"])
        self.assertEqual(plan_tickets(REPO, [feature(), rows[1], rows[2] | {"blocked_by": [link(11)]}])[0]["status"], "blocked")

    def test_invalid_placement_or_grouping_never_borrows_a_different_feature(self):
        other = issue(20, "[Auth] Add login", parent=None, sub_issues=[link(21)])
        rows = [feature(), other, issue(11, "[Auth] Add token", batch="same"),
                issue(21, "[Auth] Send token", parent=20, batch="same")]
        self.assertEqual([t["issues"] for t in plan_tickets(REPO, rows)], [[11], [21]])
        for changes in ({"parent": link(10, repository="sample/other")}, {"parent": link(10, "CLOSED")},
                        {"milestone": {"number": 2}}, {"parent": None}, {"blocked_by_stale": True},
                        {"labels": [{"name": "fleet:batch:x"}, {"name": "fleet:batch:y"}]}):
            with self.subTest(changes=changes):
                [ticket] = plan_tickets(REPO, [feature(), rows[2] | changes])
                self.assertEqual(ticket["status"], "check")
                self.assertTrue(ticket["reasons"])

    def test_only_an_idle_ticket_with_its_own_draft_can_resume(self):
        pull = draft()
        row = issue(11, "[Auth] Add token", body="Branch: `task/auth/token`", pull_requests=[link(56)], pull_request=pull)
        for fields, expected in (({}, "ready"), ({"blocked_by": [link(65)]}, "blocked"),
                                 ({"labels": [{"name": "held"}]}, "held"),
                                 ({"labels": [{"name": "wait:operator"}]}, "held"),
                                 ({"card": {"status": {"name": "Waiting"}}}, "held"),
                                 ({"leases": [{"role": "coder"}]}, "active"), ({"round": {"state": "push"}}, "active"),
                                 ({"body": ""}, "active"), ({"assignment": {"issues": [11]}}, "active"),
                                 ({"pull_requests": [link(56, repository="sample/fork")]}, "active"),
                                 ({"pull_requests": [link(56), link(57)]}, "check")):
            with self.subTest(fields=fields):
                [ticket] = plan_tickets(REPO, [feature(), row | fields])
                self.assertEqual(ticket["status"], expected)
                self.assertTrue(ticket["pulls"])
        for change in ({"number": 57}, {"state": "closed"}, {"draft": False}, {"auto_merge": {"enabled": True}},
                       {"head": None}, {"base": None}, {"head": pull["head"] | {"sha": ""}},
                       {"head": pull["head"] | {"repo": {"full_name": "sample/fork"}}},
                       {"head": pull["head"] | {"ref": "task/auth/different"}}):
            with self.subTest(change=change):
                [ticket] = plan_tickets(REPO, [feature(), row | {"pull_request": pull | change}])
                self.assertEqual(ticket["status"], "active")

    def test_existing_work_is_visible_and_never_presented_as_new_work(self):
        child = issue(11, "[Auth] Add token")
        for fields, expected in (({"pull_requests": [link(56)]}, "active"),
                                 ({"leases": [{"role": "coder"}]}, "active"),
                                 ({"labels": [{"name": "held"}]}, "held"),
                                 ({"pull_requests": [link(54), link(55)]}, "check")):
            with self.subTest(fields=fields):
                [ticket] = plan_tickets(REPO, [feature(), child | fields])
                self.assertEqual(ticket["status"], expected)
        self.assertEqual(plan_tickets(REPO, [feature(), child], stale=True)[0]["status"], "check")

    def test_label_changes_rebuild_membership_without_changing_the_issues(self):
        a = issue(11, "[Auth] Add token", batch="email-verification")
        b = issue(12, "[Auth] Send mail", labels=[{"name": "Fleet:Batch:Email-Verification"}])
        [ticket] = plan_tickets(REPO, [feature(), a, b])
        self.assertEqual(ticket["batch_label"], "fleet:batch:email-verification")
        self.assertEqual(ticket["issues"], [11, 12])
        for changes in ({"labels": []}, {"milestone": {"number": 2}}, {"labels": [{"name": "fleet:batch:other"}]}):
            self.assertEqual([t["issues"] for t in plan_tickets(REPO, [feature(), a, b | changes])], [[11], [12]])
        self.assertEqual(plan_tickets(REPO, [feature(), a, b | {"state": "closed"}])[0]["branch"], "feat/11-add-token")

    def test_a_shared_pr_cannot_redefine_the_group_or_hide_partial_coverage(self):
        a = issue(11, "[Auth] Add token", batch="verify", pull_requests=[link(31)])
        b = issue(12, "[Auth] Send mail", batch="verify")
        self.assertEqual(plan_tickets(REPO, [feature(), a, b])[0]["status"], "check")
        both = b | {"pull_requests": [link(31)]}
        self.assertEqual(plan_tickets(REPO, [feature(), a, both])[0]["status"], "active")
        split = plan_tickets(REPO, [feature(), a, both | {"labels": []}])
        self.assertEqual([ticket["status"] for ticket in split], ["check", "check"])
