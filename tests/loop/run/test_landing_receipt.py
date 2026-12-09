from fleet.store import open_project

from .support import REPO
from .test_metadata_recheck import BEFORE_AT, EDITED_AT, FAILED_AT, PASSED_AT, MetadataCase, check, landing, stamp
from .test_rounds import BRANCH, run


class LandingReceiptTest(MetadataCase):
    def second_landing_head(self):
        self.allow_resolution()
        self.approve()
        self.runs(run(self.remote_sha()))
        self.polls(4)
        [coder] = self.leases()
        head = self.commit_file("shared.txt", "permitted CI fix\n")
        self.command("push", "origin", BRANCH)
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.runs()
        self.check()
        self.assertEqual((self.ticket().state, self.patches()), ("landing", []))
        return head

    def test_a_second_landing_keeps_the_fleet_write_despite_later_pr_activity(self):
        head = self.second_landing_head()
        self.pr["updatedAt"] = stamp(240)
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_new_head_under_an_old_write_gets_its_own_deadline(self):
        head = self.second_landing_head()
        self.runs(run(head, status="in_progress", conclusion=None))
        self.clock.now += 300
        self.assertEqual(self.reasons(), [])
        self.clock.now += 400
        self.assertIn("no PR metadata run for the edited title and body appeared on the landing head within 10 minutes",
                      self.reasons())

    def test_the_deadline_starts_when_fleet_pushes_the_landing_head(self):
        self.review_push()
        self.check()
        with open_project(self.project.database) as store, store._connection:
            store._connection.execute("UPDATE tickets SET updated_at = updated_at - 900")
        self.check()
        self.assertNotEqual(self.remote_sha(), self.reviewed)
        self.clock.now += 300
        self.assertEqual(self.reasons(), [])

    def matching_draft(self, **revision):
        self.draft("CLEAN")
        self.pr.update(title="Reviewed task evidence", body="Closes #1\n\nReviewed task evidence.",
                       createdAt=BEFORE_AT, updatedAt=stamp(240), **revision)
        self.approve()
        return self.remote_sha()

    def test_an_unchanged_revision_reuses_the_passing_run_without_a_write(self):
        head = self.matching_draft(lastEditedAt=FAILED_AT)
        self.required = [check(bucket="pass", at=EDITED_AT)]
        self.runs(landing(head, EDITED_AT))
        self.check()
        self.assertEqual(self.patches(), [])
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_no_op_waits_for_a_run_created_after_the_latest_title_change(self):
        head = self.matching_draft(titleEdits={"nodes": [{"createdAt": EDITED_AT}]})
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head, FAILED_AT))
        self.assert_waiting("landing", rounds=0)
        self.runs(landing(head))
        self.check()
        self.assertEqual(self.patches(), [])
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_real_title_write_waits_even_if_the_old_run_passed_after_the_write(self):
        self.approve()
        head = self.remote_sha()
        self.pr["title"] = "Earlier title"
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head, EDITED_AT))
        self.assert_waiting("landing", rounds=0)
        self.assertEqual(len(self.patches()), 1)
        self.runs(landing(head))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_an_existing_ticket_table_gains_the_landing_evidence_columns(self):
        with open_project(self.project.database) as store:
            store._connection.execute("ALTER TABLE tickets DROP COLUMN failure")
            store._connection.execute("ALTER TABLE tickets DROP COLUMN landing_write")
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
