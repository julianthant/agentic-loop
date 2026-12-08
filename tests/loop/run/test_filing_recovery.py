from fleet.github.client import GitHubError
from fleet.store.runs import bug_tickets, unfiled_runs
from tests.loop.run.filing_support import REPO, FilingFixture


class LostReplyTest(FilingFixture):
    def lose_create(self):
        self.gh.lose_create = True
        self.fail_then_retry()

    def creates(self):
        return self.gh.names().count(f"POST repos/{REPO}/issues")

    def test_a_lost_create_closed_before_the_recovery_read_is_not_filed_again(self):
        self.lose_create()
        self.gh.states[41] = "closed"
        self.file()
        self.assertEqual((self.creates(), bug_tickets(self.database), unfiled_runs(self.database)), (1, [], []))
        self.assertTrue(any("#41 was closed" in line for line in self.logs))

    def test_the_decision_not_to_file_again_survives_a_failed_pass(self):
        self.green_then_red({"tests/test_a.py": "boom"})
        self.record(self.LATER, [])
        self.file()
        both = [{"path": path, "error": "boom"} for path in ("tests/test_a.py", "tests/test_b.py")]
        self.record(self.MERGE, both)
        self.gh.lose_create, self.gh.fail = True, {"comment"}
        with self.assertRaises(GitHubError):
            self.file()
        self.gh.states[42] = "closed"
        with self.assertRaises(GitHubError):
            self.file()
        self.gh.fail = set()
        self.file()
        self.assertEqual((self.creates(), unfiled_runs(self.database)), (2, []))

    def test_a_later_recurrence_of_a_closed_lost_create_files_a_new_bug(self):
        self.lose_create()
        self.gh.states[41] = "closed"
        self.file()
        self.record(self.LATER, [])
        self.file()
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.file()
        self.assertEqual(self.creates(), 2)

    def test_a_label_removed_before_the_lost_reply_is_reconciled_stays_removed(self):
        self.lose_create()
        self.gh.remove_label(41)
        self.file()
        self.assertEqual((self.gh.labels[41], self.label_writes()), ([], []))
        self.assertEqual({bug["issue"] for bug in bug_tickets(self.database)}, {42})

    def test_a_label_removal_older_than_a_page_of_unlabel_events_stays_removed(self):
        self.lose_create()
        self.gh.remove_label(41)
        self.gh.unlabelled[41] += ["wontfix"] * 150
        self.file()
        self.assertEqual((self.gh.labels[41], self.label_writes()), ([], []))
        self.assertEqual({bug["issue"] for bug in bug_tickets(self.database)}, {42})
