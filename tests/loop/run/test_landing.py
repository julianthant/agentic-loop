from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.orca.advisor import prepare_checkout
from fleet.store import open_project

from .support import REPO
from .test_review_rounds import ReviewCase
from .test_rounds import BRANCH, run


class LandingCase(ReviewCase):
    def setUp(self):
        super().setUp()
        self.remote = self.dir / "remote"
        self.remote.mkdir()
        self.command("init", "--bare", "-b", "main", path=self.remote)
        self.command("config", "user.name", "Fleet Tests")
        self.command("config", "user.email", "fleet@localhost")
        self.command("remote", "add", "origin", str(self.remote))
        self.command("switch", "-c", "main")
        self.commit_file("shared.txt", "base\n")
        self.command("switch", "-c", BRANCH)
        self.reviewed = self.commit_file("task.txt", "reviewed task\n")
        self.command("push", "origin", BRANCH)
        self.command("switch", "main")
        self.base = self.commit_file("shared.txt", "advanced base\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        self.body = self.progress.with_name("pr-body.md")
        self.body.write_text("Title: Reviewed task evidence\n\nReviewed task evidence.\n", encoding="utf-8")
        self.command("init", "-b", "main", path=self.project.root)
        self.command("remote", "add", "origin", str(self.remote), path=self.project.root)
        self.pr = None
        self.created = 0
        self.writes = []
        self.enterContext(patch("fleet.github.client.GitHub.graphql", side_effect=self.github_query))
        self.enterContext(patch("fleet.github.client.GitHub.rest", side_effect=self.github_rest))
        self.metadata_required = self.enterContext(patch("fleet.github.landing.LandingPulls.requires_check",
                                                         return_value=False))
        self.remote_head.side_effect = lambda repo, branch: self.remote_sha(branch)
        self.tracking.jobs = lambda repo, run_id: [{"name": "checks", "status": "completed", "conclusion": "failure"}]

    def command(self, *args, path=None):
        code, output = git(path or self.worktree, *args)
        self.assertEqual(code, 0, output)
        return output

    def commit_file(self, name, body):
        (self.worktree / name).write_text(body, encoding="utf-8")
        self.command("add", name)
        self.command("commit", "-m", f"Update {name}")
        return self.command("rev-parse", "HEAD")

    def remote_sha(self, branch=BRANCH):
        return self.command("rev-parse", f"refs/heads/{branch}", path=self.remote)

    def review_push(self):
        self.push(self.reviewed)
        self.runs(run(self.reviewed, conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertTrue(self.verdict("PUSH", self.reviewed)["accepted"])
        self.check()
        self.assertEqual((self.ticket().state, self.leases()), ("push", []))

    def approve(self):
        self.review_push()
        for _ in range(3):
            self.check()

    def draft(self, merge_state):
        self.pr = {"number": 16, "id": "PR_16", "isDraft": True, "title": "Existing title", "body": "Existing draft",
                   "headRefName": BRANCH, "baseRefName": "main", "autoMergeRequest": None,
                   "headRepository": {"nameWithOwner": REPO}, "mergeStateStatus": merge_state}

    def github_query(self, query, variables):
        if "convertPullRequestToDraft" in query:
            self.pr["isDraft"] = True
            return {"convertPullRequestToDraft": {"pullRequest": {"isDraft": True}}}
        pull = self.pr and {"headRefOid": self.remote_sha()} | self.pr
        return {"repository": {"pullRequests": {"nodes": [pull] if pull else []}}}

    def github_rest(self, method, path, fields):
        self.writes.append((method, path, fields))
        if method == "POST":
            self.created += 1
            self.pr = {"number": 16, "id": "PR_16", "isDraft": fields["draft"],
                       "title": fields["title"], "body": fields["body"],
                       "headRefName": BRANCH, "baseRefName": "main", "autoMergeRequest": None,
                       "headRepository": {"nameWithOwner": REPO}}
        else:
            self.pr.update(fields)
        return self.pr | {"updated_at": "2026-01-01T00:00:00Z"}

    def conflict(self):
        self.reviewed = self.commit_file("shared.txt", "task edits the same line\n")
        self.command("push", "origin", BRANCH)

    def resolve(self, *, change_task=False):
        [coder] = self.leases()
        self.assertEqual(git(self.worktree, "merge", "--no-edit", self.base)[0], 1)
        (self.worktree / "shared.txt").write_text("combined resolution\n", encoding="utf-8")
        self.command("add", "shared.txt")
        if change_task:
            (self.worktree / "task.txt").write_text("unreviewed task\n", encoding="utf-8")
            self.command("add", "task.txt")
        self.command("commit", "-m", "Resolve base merge")
        self.command("push", "origin", BRANCH)
        head = self.remote_sha()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.runs()
        self.check()
        return head

    def allow_resolution(self):
        (self.project.root / "fleet.toml").write_text(
            'repository = "example-org/example-app"\nboard = 1\nbase_branch = "main"\n'
            'task_ci_workflow = "ci.yml"\nrelease_workflow = "ci.yml"\nstaging_branch = "main"\n'
            'production_branch = "main"\nlanding_allow_paths = ["shared.txt"]\n[hosts.mac]\ncheckout = "."\n',
            encoding="utf-8",
        )


class LandingTest(LandingCase):
    def test_unleased_push_reuses_clean_draft_and_lands_on_green_merged_head(self):
        self.draft("CLEAN")
        self.review_push()
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.check()
        merged_head = self.remote_sha()
        self.command("merge-base", "--is-ancestor", self.base, merged_head)
        self.assertNotEqual(merged_head, self.reviewed)
        self.runs(run(merged_head, conclusion="success", number=102))
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
        self.assertEqual(self.pr["body"], "Closes #1\n\nReviewed task evidence.")
        self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])
        self.assertIn("--auto", gh.call_args.args[0])
        self.assertEqual(gh.call_args.args[0][-2:], ["--match-head-commit", merged_head])
        self.assertEqual((self.created, self.leases(), self.coders()), (0, [], []))

    def test_unleased_push_routes_dirty_draft_with_untracked_file_to_landing_coder(self):
        self.conflict()
        self.review_push()
        self.draft("DIRTY")
        previous_base = self.command("rev-parse", f"{self.base}^")
        with open_project(self.project.database) as store:
            self.assertTrue(store.enter_landing(self.ticket(), "push", base=previous_base))
        local_file = self.worktree / ".DS_Store"
        local_file.write_bytes(b"local file")
        self.check()
        self.assertEqual(self.ticket().state, "landing_retry")
        self.check()
        [coder] = self.coders()
        self.assertIn("shared.txt", coder["brief"])
        self.assertIn(f"Merge base {self.base}", coder["brief"])
        self.assertEqual(self.remote_sha(), self.reviewed)
        self.assertEqual(local_file.read_bytes(), b"local file")
        self.assertTrue(self.pr["isDraft"])

    def test_unleased_push_surfaces_dirty_worktree_in_needs_a_decision(self):
        self.draft("CLEAN")
        self.review_push()
        path = self.worktree / "task.txt"
        path.write_text("uncommitted edit\n", encoding="utf-8")
        self.check()
        [decision] = self.check()["decisions"]
        self.assertEqual(decision["issue"], 1)
        self.assertIn("worktree has local changes", decision["reason"])
        self.assertEqual(self.ticket().state, "push")
        self.assertEqual(self.remote_sha(), self.reviewed)
        self.assertEqual(path.read_text(encoding="utf-8"), "uncommitted edit\n")
        path.write_text("reviewed task\n", encoding="utf-8")
        self.clock.now += 61
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(self.check()["decisions"], [])

    def gated_round(self):
        row = self.tracking.rows[0]
        row["body"] += "\nGate: `copy proof`\n"
        row["comments"] = []
        self.approve()
        head = self.remote_sha()
        self.assertNotEqual(head, self.reviewed)
        self.assertEqual(self.ticket().state, "landing")
        self.runs(run(head, conclusion="success", number=102))
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(4):
                self.check()
        return row, head

    def test_gated_ticket_merges_development_first_and_starts_one_gate_round_on_the_merged_head(self):
        row, head = self.gated_round()
        self.assertEqual(self.remote_sha(), head)
        self.assertEqual(self.ticket().state, "coding")
        [coder] = self.coders()
        self.assertIn(f"Gate round: run the copy proof gate once on head {head}", coder["brief"])
        self.assertIn(f"fleet done --pushed {head}", coder["brief"])
        self.assertEqual(self.ticket().ci_rounds, 0)
        self.assertTrue(self.pr["isDraft"])

    def test_development_is_not_merged_while_the_gate_round_runs(self):
        _, head = self.gated_round()
        self.command("switch", "main")
        self.commit_file("later.txt", "later development\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        for _ in range(3):
            self.check()
        self.assertEqual(self.remote_sha(), head)
        self.assertEqual(len(self.coders()), 1)

    def test_gate_round_hands_back_on_the_unchanged_head_and_is_not_repeated(self):
        row, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha, ticket.notes), ("landing", head, "Gate round handed back."))
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(4):
                self.check()
            self.assertEqual((self.ticket().state, len(self.coders())), ("landing", 1))
            self.assertIn(f"gate pending: copy proof (head {head[:10]})",
                          [item["reason"] for item in self.check()["decisions"]])

        row["comments"].append({"author_association": "OWNER",
                                "body": f"Ruling: copy proof gate **cleared** for {head} (acceptance at comment 123)."})
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
            self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])

    def test_cleared_gate_lands_the_proved_head_although_development_moved(self):
        row, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.command("switch", "main")
        self.commit_file("later.txt", "later development\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        row["comments"].append({"author_association": "OWNER",
                                "body": f"Ruling: copy proof gate **cleared** for {head}."})
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
            self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])
        self.assertEqual(self.remote_sha(), head)

    def test_gate_hold_ends_after_the_configured_timeout(self):
        row, head = self.gated_round()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.command("switch", "main")
        self.commit_file("later.txt", "later development\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        self.loop.machine = self.loop.machine | {"gate_hold_minutes": 1}
        self.clock.now += 61
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result):
            for _ in range(3):
                self.check()
        self.assertNotEqual(self.remote_sha(), head)

    def test_gate_carry_requires_a_prior_clearance(self):
        row = self.tracking.rows[0]
        row["body"] += "\nGate: copy proof\n"
        row["comments"] = [{"author_association": "OWNER",
                            "body": f"Ruling: the cleared copy-proof gate carries to head {self.reviewed}."}]
        self.approve()
        self.assertEqual(self.ticket().state, "landing")
        self.assertTrue(self.pr["isDraft"])
        self.assertTrue(self.ticket().blocked.startswith("gate pending: copy proof"))

    def test_recorded_merge_on_wrong_head_replaces_a_gate_hold(self):
        self.approve()
        self.tracking.rows[0]["body"] += "\nGate: copy proof\n"
        self.check()
        self.assertEqual(self.ticket().blocked, f"gate pending: copy proof (head {self.remote_sha()[:10]})")

        self.tracking.pull_requests["16"] = {
            "number": 16, "state": "MERGED", "base": {"ref": "main"},
            "head": {"ref": BRANCH, "sha": self.reviewed, "repo": {"full_name": REPO}},
        }
        for _ in range(2):
            self.check()
        self.assertEqual(self.ticket().blocked, "A recorded PR merged on a different head or base. Inspect before cleaning up.")

    def test_explicit_no_gate_allows_landing(self):
        self.tracking.rows[0]["body"] += "\nGate: `NONE`\n"
        self.approve()
        self.assertEqual(self.ticket().state, "landing")
        self.assertTrue(self.pr["isDraft"])

    def test_clean_merge_carries_review_without_a_coder_and_opens_one_draft(self):
        opened_on = []

        def write(method, path, fields):
            opened_on.append(self.remote_sha())
            return self.github_rest(method, path, fields)

        with patch("fleet.github.client.GitHub.rest", side_effect=write):
            self.approve()
        self.assertEqual(opened_on, [self.reviewed])
        merged_head = self.remote_sha()
        self.assertNotEqual(merged_head, self.reviewed)
        self.command("merge-base", "--is-ancestor", self.base, merged_head)
        self.command("merge-base", "--is-ancestor", self.reviewed, merged_head)
        self.assertEqual(self.command("diff", "--name-only", self.base, merged_head), "task.txt")
        self.assertEqual((self.ticket().state, self.leases(), self.coders()), ("landing", [], []))
        self.assertEqual(self.created, 1)
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["body"], "Closes #1\n\nReviewed task evidence.")
        self.runs(run(merged_head, conclusion="success", number=102))
        with patch("fleet.github.landing.gh", return_value=SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")) as gh:
            self.check()
        self.assertEqual(self.pr["body"], "Closes #1\n\nReviewed task evidence.")
        self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])
        self.assertEqual(gh.call_args.args[0][-2:], ["--match-head-commit", merged_head])

    def test_conflict_starts_one_coder_with_conflicting_paths_and_progress(self):
        self.conflict()
        self.approve()
        [coder] = self.coders()
        self.assertIn("shared.txt", coder["brief"])
        self.assertIn("Resume the tests here", coder["brief"])
        self.assertEqual(self.remote_sha(), self.reviewed)
        self.assertEqual(self.created, 0)

    def test_landing_conflict_wakes_parked_coder_with_conflicting_paths(self):
        original = self.make_parkable()
        self.conflict()
        self.approve()
        for _ in range(2):
            self.check()
        [mail] = [fields for verb, fields in self.orcas["mac"].calls if verb == "send_mail"]
        self.assertEqual(mail["to"], original.terminal)
        self.assertIn("shared.txt", mail["body"])
        self.assertIn("Merge base", mail["body"])
        self.assertEqual([lease.session for lease in self.leases()], [original])
        self.assertEqual(self.coders(), [])

    def test_allowed_path_only_resolution_carries_push(self):
        self.conflict()
        self.allow_resolution()
        self.approve()
        self.resolve()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(len(self.reviewers()), 1)

    def test_unreviewed_merge_resolution_returns_to_ci_and_review(self):
        self.conflict()
        self.allow_resolution()
        self.approve()
        head = self.resolve(change_task=True)
        self.assertEqual(self.ticket().state, "ci_pending")
        self.runs(run(head, conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, head)
        self.assertEqual(len(self.reviewers()), 2)

    def test_red_ci_after_base_merge_starts_one_landing_coder(self):
        self.approve()
        self.runs(run(self.remote_sha()))
        for _ in range(4):
            self.check()
        [coder] = self.coders()
        self.assertIn("Landing CI failed", coder["brief"])
        self.assertIn("expected the saved value", coder["brief"])
        self.assertTrue(self.pr["isDraft"])

    def test_required_check_failure_holds_ready_and_starts_a_coder_even_with_green_workflow(self):
        self.approve()
        self.runs(run(self.remote_sha(), conclusion="success"))
        payload = (b'[{"bucket":"fail","name":"required check","link":"https://github.test/check"},'
                   b'{"bucket":"fail","name":"PR metadata","link":"https://github.test/metadata"}]')
        with patch("fleet.github.landing.gh", return_value=SimpleNamespace(returncode=0, stdout=payload, stderr=b"")) as gh:
            for _ in range(4):
                self.check()
        [coder] = self.coders()
        self.assertIn("required check", coder["brief"])
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks"])

    def test_repeated_red_landing_rounds_stop_at_the_retry_limit(self):
        self.allow_resolution()
        self.approve()
        for attempt in range(1, 4):
            self.runs(run(self.remote_sha()))
            for _ in range(4):
                result = self.check()
            if attempt == 3:
                break
            [coder] = self.leases()
            head = self.commit_file("shared.txt", f"permitted CI fix {attempt}\n")
            self.command("push", "origin", BRANCH)
            self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
            self.runs()
            self.check()
            self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(len(self.coders()), 2)
        self.assertEqual(self.leases(), [])
        [decision] = result["decisions"]
        self.assertEqual(decision["reason"], "stuck: 3 CI or landing rounds")

    def test_landing_closes_parked_coder(self):
        self.approve()
        close = ("close_terminal", {"terminal": "term_old_1"})
        self.assertNotIn(close, self.orcas["mac"].calls)
        sha = self.remote_sha()
        self.tracking.rows[0].update(state="closed", pull_request={"number": 16, "state": "MERGED", "head": {
            "ref": self.ticket().branch, "sha": sha, "repo": {"full_name": REPO},
        }})
        self.check()
        self.assertIn(close, self.orcas["mac"].calls)

    def test_merge_clears_owned_worktree_entry_branch_and_terminals(self):
        self.approve()
        sha = self.remote_sha()
        pull = {"number": 16, "state": "MERGED", "head": {
            "ref": BRANCH, "sha": sha, "repo": {"full_name": REPO},
        }}
        self.command("fetch", "origin", BRANCH, path=self.project.root)
        self.command("update-ref", "refs/heads/main", sha, path=self.project.root)
        self.command("branch", BRANCH, sha, path=self.project.root)
        advisor = self.project.database.parent / "tickets" / "1" / "advisor"
        prepare_checkout(self.worktree, advisor, sha)
        ticket = self.tracking.rows[0]
        ticket.update(state="closed", pull_request=None)
        self.tracking.pull_requests["16"] = pull
        orca = self.orcas["mac"]
        orca.call = lambda *args: {"worktree": {
            "projectId": f"github:{REPO}", "branch": BRANCH, "head": sha,
        }}
        for _ in range(3):
            self.check()
        self.assertEqual(ticket["card"]["status"], {"name": "Done"})
        self.assertNotIn(BRANCH, orca.worktrees)
        self.assertEqual(self.command("branch", "--list", BRANCH, path=self.project.root), "")
        self.assertFalse(advisor.exists())
        self.assertEqual(self.command("ls-remote", "origin", f"refs/heads/{BRANCH}"), "")
        with open_project(self.project.database) as store:
            self.assertEqual(store.owned(1), [])
        self.assertIn(("close_terminal", {"terminal": "term_1"}), orca.calls)
