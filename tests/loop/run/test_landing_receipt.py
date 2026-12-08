from fleet.store import open_project

from .support import REPO
from .test_metadata_recheck import PASSED_AT, MetadataCase, check, landing, stamp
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

    def test_an_unchanged_body_with_no_recorded_write_is_written_again(self):
        self.approve()
        head = self.remote_sha()
        with open_project(self.project.database) as store, store._connection:
            store._connection.execute("UPDATE tickets SET landing_write = NULL")
        self.pr["updatedAt"] = stamp(240)
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head))
        self.polls(2)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_an_existing_ticket_table_gains_the_landing_evidence_columns(self):
        with open_project(self.project.database) as store:
            store._connection.execute("ALTER TABLE tickets DROP COLUMN failure")
            store._connection.execute("ALTER TABLE tickets DROP COLUMN landing_write")
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
