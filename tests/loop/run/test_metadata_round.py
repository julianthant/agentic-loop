from fleet.loop.run.inputs import TrackingError

from .test_metadata_recheck import FAILED_AT, PASSED_AT, REWRITTEN_AT, MetadataCase, check, landing
from .test_rounds import BRANCH


class MetadataRoundTest(MetadataCase):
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
        self.assertIn("do not commit or push", brief)
        self.assertIn(f"fleet done --pushed {head}", brief)
        self.assertEqual((self.ticket().source, self.ticket().ci_rounds, self.merges()), ("landing", 1, []))

    def test_file_edit_rechecks_the_same_head_and_waits_for_the_new_run(self):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, FAILED_AT))
        self.required = [check()]
        self.polls(4)
        owner = self.owner()
        self.body.write_text("Title: Updated task\n\nDocs impact explained.\n", encoding="utf-8")
        original = self.pr["body"]
        self.pr["body"] = "Concurrent edit."
        self.refused(head, owner)
        self.required.append(check("checks"))
        self.refused(head, owner)
        self.required.pop()
        self.pr["body"] = original
        self.push(head, owner=owner)
        self.assert_waiting("landing")
        self.assertEqual(self.patches(), [{"title": "Updated task", "body": "Closes #1\n\nDocs impact explained."}])
        self.required = [check(bucket="pass", at=PASSED_AT, run=103)]
        self.runs(landing(head, number=103))
        self.check()
        [merge] = self.merges()
        self.assertEqual(merge[-2:], ["--match-head-commit", head])
        self.assertEqual((self.remote_sha(), len(self.reviewers()), len(self.coders())), (head, 1, 1))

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
                self.push(head, owner=self.owner())
                self.runs()
                self.polls(2)
        self.assertEqual(self.reasons(), ["stuck: 3 CI or landing rounds"])
        self.assertEqual((len(self.coders()), self.leases(), self.merges()), (2, [], []))

    def failed_metadata(self):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, FAILED_AT))
        self.required = [check()]
        self.polls(4)
        return head, self.owner()

    def test_unchanged_or_effectively_identical_file_keeps_the_original_round(self):
        head, owner = self.failed_metadata()
        for contents in (self.body.read_text(), "  Title: Reviewed task evidence  \n\n Reviewed task evidence. \n",
                         "Title: Reviewed task evidence\n\nCloses #1\n\nReviewed task evidence.\n"):
            self.body.write_text(contents, encoding="utf-8")
            code, output = self.invoke("--pushed", head, owner=owner)
            self.assertEqual(code, 1, output)
            self.assertIn("pr-body.md", output)
            self.polls()
            self.assertEqual((self.ticket().ci_rounds, len(self.coders()), self.patches()), (1, 1, []))
            self.assertEqual(self.owner(), owner)

    def test_edit_after_handback_holds_landing_without_overwriting_the_pr(self):
        head, owner = self.failed_metadata()
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        self.push(head, owner=owner)
        self.edit("Other author's edit")
        self.polls(4)
        self.assertIn("changed", self.ticket().blocked)
        self.assertEqual(self.pr["body"], "Other author's edit")
        self.assertEqual((self.patches(), self.merges(), self.ticket().ci_rounds), ([], [], 1))

    def test_changed_file_after_handback_cannot_republish_the_failed_body(self):
        head, owner = self.failed_metadata()
        original = self.body.read_text()
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        self.push(head, owner=owner)
        self.body.write_text(original, encoding="utf-8")
        self.polls(4)
        self.assertIn("changed", self.ticket().blocked)
        self.assertEqual((self.patches(), self.merges(), self.ticket().ci_rounds), ([], [], 1))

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
        self.assertNotIn("do not commit or push", coder["brief"])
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
        self.assertNotIn("do not commit or push", coder["brief"])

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

    def test_failed_run_cannot_count_again_when_edit_shares_its_timestamp(self):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, REWRITTEN_AT))
        self.required = [check(at=REWRITTEN_AT)]
        self.polls(4)
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        self.push(head, owner=self.owner())
        self.assert_waiting("landing")
        self.assertEqual(len(self.coders()), 1)

    def test_older_tied_pass_and_failure_cannot_settle_a_correction(self):
        self.approve()
        head = self.remote_sha()
        older = landing(head, REWRITTEN_AT, number=101)
        failed = landing(head, REWRITTEN_AT)
        self.runs(older, failed)
        self.required = [check(at=REWRITTEN_AT), check(bucket="pass", at=REWRITTEN_AT, run=101)]
        self.polls(4)
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        self.push(head, owner=self.owner())
        self.assert_waiting("landing")
        self.required = [check(at=REWRITTEN_AT), check(at=REWRITTEN_AT, run=101)]
        self.assert_waiting("landing")
        self.assertEqual(len(self.coders()), 1)
        self.runs(older, failed, landing(head, number=103))
        self.required = [check(bucket="pass", at=PASSED_AT, run=103)]
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_corrected_pr_follows_two_consecutive_base_advances(self):
        head, owner = self.failed_metadata()
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        self.push(head, owner=owner)
        for number in (103, 104):
            self.command("switch", "main")
            self.commit_file("later.txt", f"Base advance {number}\n")
            self.command("push", "origin", "main")
            self.command("switch", BRANCH)
            self.polls(2 if number == 103 else 3)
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
        self.push(head, owner=owner)
        self.polls(6)
        self.assertEqual(self.patches(), [{"title": "Updated task", "body": "Closes #1\n\nCorrection."}])
        self.assertEqual((self.remote_sha(), self.ticket().ci_rounds, self.merges()), (head, 2, []))
        first, recovery = self.coders()
        self.assertIn("do not commit or push", first["brief"])
        self.assertIn("Required checks failed", recovery["brief"])
        self.assertIn("checks https://github.test/", recovery["brief"])
        self.assertNotIn("do not commit or push", recovery["brief"])

    def test_remote_multiline_crlf_correction_matches_the_handback_digest(self):
        head, owner = self.failed_metadata()
        correction = "Title: Updated task\r\n\r\nFirst line.\r\nSecond line.\r\n"
        self.body.write_bytes(correction.encode())
        self.push(head, owner=owner)
        self.check()
        self.loop.local_host = "other"
        remote = self.orcas["mac"]
        remote.terminal_replies.append((0, correction))
        self.check()
        self.assertEqual(remote.terminal_replies, [])
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual(self.patches(), [{"title": "Updated task", "body": "Closes #1\n\nFirst line.\nSecond line."}])
        self.assertEqual(self.remote_sha(), head)
