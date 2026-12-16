from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.inputs import TrackingError

from .test_metadata_recheck import FAILED_AT, PASSED_AT, REWRITTEN_AT, MetadataCase, check, landing
from .test_rounds import BRANCH


class CorrectionCase(MetadataCase):
    def prepare(self, owner):
        code, output = self.invoke("--prepare-metadata", owner=owner)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.owner(), owner)

    def empty_commit(self):
        self.command("commit", "--allow-empty", "-m", "Retry metadata")
        self.command("push", "origin", BRANCH)
        head = self.remote_sha()
        self.progress.write_text(f"Pushed {head}.\n")
        return head

    def correct(self, owner):
        self.prepare(owner)
        head = self.empty_commit()
        self.push(head, owner=owner)
        return head

    def failed_metadata(self):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, FAILED_AT))
        self.required = [check()]
        self.polls(4)
        return head, self.owner()


class MetadataRoundTest(CorrectionCase):
    def test_failed_check_briefs_one_coder_with_only_its_errors(self):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, FAILED_AT))
        self.required = [check()]
        self.tracking.ci_errors = lambda repo, sha, cursor: {"jobs": [
            {"run_id": 102, "name": "PR metadata", "errors": ["Missing docs impact"]},
            {"run_id": 102, "name": "other", "errors": ["wrong job"]},
            {"run_id": 101, "name": "PR metadata", "errors": ["old failure"]},
        ]}
        self.polls(5)
        [coder] = self.coders()
        brief = coder["brief"]
        self.assertIn("Missing docs impact", brief)
        self.assertNotIn("wrong job", brief)
        self.assertNotIn("old failure", brief)
        self.assertIn("roadmap/tickets/1/pr-body.md", brief)
        self.assertNotIn("names:check", brief)
        self.assertNotIn("Before preparing metadata, run", brief)
        self.assertIn("fleet done --prepare-metadata", brief)
        self.assertIn("one empty commit", brief)
        self.assertIn("fleet done --pushed <new sha>", brief)
        self.assertEqual((self.ticket().source, self.ticket().ci_rounds, self.merges()), ("landing", 1, []))

    def test_metadata_brief_uses_the_project_check_on_the_round_files(self):
        config = self.project.root / "fleet.toml"
        config.write_text(
            """metadata_check = 'title=$(sed -n "1s/^Title: *//p" {pr_body}) && """
            """npm run names:check -- --draft {pr_body} --branch {branch} --base {base} """
            """--title "$title" && grep -Fxq "Closes #{issue}" {pr_body}'\n""" + config.read_text()
        )
        self.failed_metadata()
        brief = self.coders()[-1]["brief"]
        command = (f'title=$(sed -n "1s/^Title: *//p" {self.body}) && '
                   f'npm run names:check -- --draft {self.body} --branch task/a --base main '
                   f'--title "$title" && grep -Fxq "Closes #1" {self.body}')
        self.assertLess(brief.index(command), brief.index("fleet done --prepare-metadata"))
        self.assertNotIn("--closing-line", brief)

    def test_preparation_requires_owner_and_original_pr_then_confirms_before_push(self):
        head, owner = self.failed_metadata()
        self.body.write_text("Title: Updated task\n\nDocs impact explained.\n")
        original = self.pr.copy()
        for change in ({"number": 17}, {"baseRefName": "other"},
                       {"headRefOid": self.reviewed}):
            self.pr = original | change
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        self.pr = original
        self.assertEqual(self.invoke("--prepare-metadata", owner=("wrong", "session"))[0], 1)
        self.assertEqual(self.patches(), [])
        self.prepare(owner)
        self.prepare(owner)
        self.assertEqual(self.remote_sha(), head)
        self.assertEqual(self.patches(), [{"title": "Updated task", "body": "Closes #1\n\nDocs impact explained."}])
        self.refused(head, owner)

    def test_preparation_cannot_restore_the_failed_body(self):
        _, owner = self.failed_metadata()
        original = self.body.read_text()
        self.body.write_text("Title: Task\n\nCorrection.")
        self.prepare(owner)
        self.body.write_text(original)
        code, output = self.invoke("--prepare-metadata", owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("pr-body.md", output)
        self.assertEqual((self.owner(), len(self.patches()), self.pr["body"]), (owner, 1, "Closes #1\n\nCorrection."))

    def test_retry_confirms_a_landed_patch_after_readback_failed(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")

        def read(query, variables):
            if self.patches():
                raise GitHubError("readback unavailable")
            return self.github_query(query, variables)

        with patch("fleet.github.client.GitHub.graphql", side_effect=read):
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        self.assertEqual(self.owner(), owner)
        self.prepare(owner)
        self.assertEqual(len(self.patches()), 1)
        self.push(self.empty_commit(), owner=owner)
        self.assertEqual(self.ticket().state, "landing_check")

    def test_lost_write_response_can_be_confirmed_before_push_without_rewriting(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")

        def lost_response(method, path, fields):
            self.github_rest(method, path, fields)
            raise GitHubError("response lost")

        with patch("fleet.github.client.GitHub.rest", side_effect=lost_response):
            self.prepare(owner)
        self.prepare(owner)
        self.assertEqual(len(self.patches()), 1)

    def test_unconfirmed_write_cannot_authorize_a_push(self):
        _, owner = self.failed_metadata()
        original = self.body.read_text()
        self.body.write_text("Title: Task\n\nCorrection.")
        with patch("fleet.github.client.GitHub.rest", return_value={"updated_at": REWRITTEN_AT}):
            code, output = self.invoke("--prepare-metadata", owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("did not confirm", output)
        self.body.write_text(original)
        self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        self.edit("Closes #1\n\nCorrection.")
        self.pr["title"] = "Task"
        head = self.empty_commit()
        self.assertEqual(self.invoke("--pushed", head, owner=owner)[0], 1)
        self.assertEqual(self.owner(), owner)

    def test_new_head_without_preparation_is_refused(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        head = self.empty_commit()
        code, output = self.invoke("--pushed", head, owner=owner)
        self.assertEqual(code, 1)
        self.assertIn("--prepare-metadata", output)
        self.assertEqual((self.owner(), self.patches()), (owner, []))

    def test_already_published_file_confirms_without_a_write_or_handback_read(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        self.pr.update(title="Task", body="Closes #1\n\nCorrection.")
        self.prepare(owner)
        self.assertEqual(self.patches(), [])
        head = self.empty_commit()
        with patch("fleet.github.client.GitHub.graphql", side_effect=AssertionError("unexpected handback read")):
            self.push(head, owner=owner)
        self.assertEqual(self.ticket().state, "landing_check")

    def test_title_only_correction_changes_the_failed_pair(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Corrected title\n\nReviewed task evidence.")
        self.prepare(owner)
        self.assertEqual(self.patches(), [{"title": "Corrected title", "body": "Closes #1\n\nReviewed task evidence."}])

    def test_repeated_metadata_failures_stop_at_the_landing_limit(self):
        self.approve()
        head = self.remote_sha()
        for attempt in range(1, 4):
            number = 101 + attempt
            self.required = [check(at=PASSED_AT, run=number)]
            self.runs(landing(head, number=number))
            self.polls(4)
            self.assertEqual(self.ticket().ci_rounds, attempt)
            if attempt < 3:
                self.body.write_text(f"Title: Task\n\nCorrection {attempt}.\n", encoding="utf-8")
                head = self.correct(self.owner())
                self.required = []
                self.runs()
                self.polls(2)
        self.assertEqual(self.reasons(), ["stuck: 3 CI or landing rounds"])
        self.assertEqual((len(self.coders()), self.leases(), self.merges()), (2, [], []))

    def test_unchanged_or_effectively_identical_file_keeps_the_original_round(self):
        head, owner = self.failed_metadata()
        for contents in (self.body.read_text(), "  Title: Reviewed task evidence  \n\n Reviewed task evidence. \n",
                         "Title: Reviewed task evidence\n\nCloses #1\n\nReviewed task evidence.\n"):
            self.body.write_text(contents, encoding="utf-8")
            code, output = self.invoke("--prepare-metadata", owner=owner)
            self.assertEqual(code, 1, output)
            self.assertIn("pr-body.md", output)
            self.polls()
            self.assertEqual((self.ticket().ci_rounds, len(self.coders()), self.patches()), (1, 1, []))
            self.assertEqual(self.owner(), owner)

    def test_red_metadata_waits_for_task_ci_and_routes_a_mixed_failure_normally(self):
        self.approve()
        head = self.remote_sha()
        metadata_run = landing(head, FAILED_AT, path=".github/workflows/pr.yml", conclusion="failure")
        self.required = [check()]
        self.tracking.jobs = lambda repo, run_id: [
            {"name": "PR metadata" if run_id == 102 else "checks", "conclusion": "failure", "status": "completed"}]
        self.runs(metadata_run)
        self.assert_waiting("landing", rounds=0)
        self.runs(metadata_run, landing(head, number=101, status="in_progress", conclusion=None))
        self.assert_waiting("landing", rounds=0)
        self.runs(metadata_run, landing(head, number=101, conclusion="failure"))
        self.polls(4)
        [coder] = self.coders()
        self.assertIn("Landing CI failed", coder["brief"])
        self.assertNotIn("--prepare-metadata", coder["brief"])
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_red_metadata_waits_for_other_required_checks(self):
        self.approve()
        self.runs(landing(self.remote_sha(), FAILED_AT))
        self.required = [check(), check("checks", bucket="pending")]
        self.assert_waiting("landing", rounds=0)
        self.required = [check(), check("checks")]
        self.polls(4)
        [coder] = self.coders()
        self.assertIn("Required checks failed", coder["brief"])
        self.assertNotIn("--prepare-metadata", coder["brief"])

    def test_unavailable_logs_do_not_block_a_definitive_failure(self):
        self.approve()
        url = "https://github.test/actions/runs/102"
        self.runs(landing(self.remote_sha(), FAILED_AT, html_url=url))
        self.required = [check()]
        self.tracking.ci_errors = lambda repo, sha, cursor: {"jobs": [
            {"run_id": 102, "name": "PR metadata", "errors": [], "error": "log unavailable"}]}
        self.polls(5)
        [coder] = self.coders()
        self.assertIn(url, coder["brief"])
        self.assertIn("error lines unavailable", coder["brief"])
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_tracking_failure_keeps_the_metadata_errors_already_read(self):
        def errors(repo, sha, cursor):
            if cursor:
                raise TrackingError("tracking unavailable")
            return {"next": "more", "jobs": [
                {"run_id": 102, "name": "PR metadata", "errors": ["Missing docs impact"]}]}

        self.tracking.ci_errors = errors
        self.failed_metadata()
        [coder] = self.coders()
        self.assertIn("Missing docs impact", coder["brief"])
        self.assertIn("error lines unavailable", coder["brief"])

    def tied_runs(self):
        self.approve()
        old = self.remote_sha()
        older = landing(old, REWRITTEN_AT, number=101)
        failed = landing(old, REWRITTEN_AT)
        self.runs(older, failed)
        self.required = [check(at=REWRITTEN_AT), check(bucket="pass", at=REWRITTEN_AT, run=101)]
        self.polls(4)
        self.body.write_text("Title: Updated task\n\nCorrection.\n")
        head = self.correct(self.owner())
        self.assertNotEqual(old, head)
        self.assertEqual(self.command("rev-parse", old + "^{tree}"), self.command("rev-parse", head + "^{tree}"))
        self.assert_waiting("landing")
        self.required = [check(at=REWRITTEN_AT), check(at=REWRITTEN_AT, run=101)]
        self.assert_waiting("landing")
        self.required = [check(bucket="pending", run=103)]
        self.assert_waiting("landing")
        self.assertEqual(len(self.coders()), 1)
        self.runs(older, failed, landing(head, REWRITTEN_AT, number=103, path=".github/workflows/pr.yml"))
        return head

    def test_tied_new_pass_lands_on_equal_tree_without_another_task_run(self):
        head = self.tied_runs()
        self.required = [check(bucket="pass", at=REWRITTEN_AT, run=103)]
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])
        self.assertEqual((len(self.reviewers()), len(self.coders())), (1, 1))

    def test_tied_new_failure_counts_once(self):
        self.tied_runs()
        self.required = [check(at=REWRITTEN_AT, run=103)]
        self.polls(5)
        self.assertEqual((self.ticket().ci_rounds, len(self.coders()), self.merges()), (2, 2, []))

    def test_failed_task_workflow_cannot_supply_green_ci_for_an_empty_commit(self):
        self.approve()
        self.runs(landing(self.remote_sha(), FAILED_AT, conclusion="failure"))
        self.tracking.jobs = lambda repo, run_id: [
            {"name": "PR metadata", "status": "completed", "conclusion": "failure"}]
        self.required = [check()]
        self.polls(4)
        self.body.write_text("Title: Task\n\nCorrection.")
        head = self.correct(self.owner())
        self.required = [check(bucket="pass", run=103)]
        self.runs(landing(head, number=103, path=".github/workflows/pr.yml"))
        self.assert_waiting("landing")
        self.runs(landing(head, number=104))
        self.required = [check(bucket="pass", run=104)]
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_changed_tree_waits_for_fresh_task_ci(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Updated task\n\nCorrection.\n")
        self.prepare(owner)
        head = self.commit_file("task.txt", "unreviewed change\n")
        self.command("push", "origin", BRANCH)
        self.push(head, owner=owner)
        self.required = [check(bucket="pass", run=103)]
        self.runs(landing(head, number=103, path=".github/workflows/pr.yml"))
        self.assert_waiting("ci_pending")
        self.runs(landing(head, number=104))
        self.check()
        self.assertEqual(self.ticket().state, "ci_green")

    def test_corrected_pr_follows_two_consecutive_base_advances(self):
        head, owner = self.failed_metadata()
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        head = self.correct(owner)
        for number in (103, 104):
            self.command("switch", "main")
            self.commit_file("later.txt", f"Base advance {number}\n")
            self.command("push", "origin", "main")
            self.command("switch", BRANCH)
            self.polls(4 if number == 103 else 3)
            self.assertIsNone(self.ticket().blocked)
            self.assertNotEqual(self.remote_sha(), head)
            self.assertEqual(self.ticket().reviewed_sha, head)
            head = self.remote_sha()
            self.runs(landing(head, number=number))
            self.required = [check(bucket="pass", at=PASSED_AT, run=number)]
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])
        self.assertEqual(self.patches(), [{"title": "Updated task", "body": "Closes #1\n\nCorrection."}])

    def test_late_required_failure_preserves_correction_and_routes_ordinary_recovery(self):
        head, owner = self.failed_metadata()
        self.required.append(check("checks"))
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        head = self.correct(owner)
        self.runs(landing(head, number=103))
        self.polls(6)
        self.assertEqual(self.patches(), [{"title": "Updated task", "body": "Closes #1\n\nCorrection."}])
        self.assertEqual((self.remote_sha(), self.ticket().ci_rounds, self.merges()), (head, 2, []))
        first, recovery = self.coders()
        self.assertIn("--prepare-metadata", first["brief"])
        self.assertIn("Required checks failed", recovery["brief"])
        self.assertIn("checks https://github.test/", recovery["brief"])
        self.assertNotIn("--prepare-metadata", recovery["brief"])

    def test_prepared_multiline_crlf_correction_needs_no_remote_file_read(self):
        head, owner = self.failed_metadata()
        correction = "Title: Updated task\r\n\r\nFirst line.\r\nSecond line.\r\n"
        self.body.write_bytes(correction.encode())
        head = self.correct(owner)
        self.check()
        self.loop.local_host = "other"
        remote = self.orcas["mac"]
        remote.terminal_replies.append((0, correction))
        self.check()
        self.assertEqual(remote.terminal_replies, [(0, correction)])
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual(self.patches(), [{"title": "Updated task", "body": "Closes #1\n\nFirst line.\nSecond line."}])
        self.assertEqual(self.remote_sha(), head)
