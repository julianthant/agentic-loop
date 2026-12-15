from .test_landing import LandingCase
from .test_rounds import run


class LandingWithoutCITest(LandingCase):
    def setUp(self):
        super().setUp()
        self.approve()
        self.head = self.remote_sha()
        self.runs()

    def move_base(self):
        self.command("switch", "main")
        base = self.commit_file("task.txt", "competing change\n")
        self.command("push", "origin", "main")
        self.command("switch", self.ticket().branch)
        return base

    def test_unknown_is_rechecked_and_conflict_retries_with_current_base_and_paths(self):
        base = self.move_base()
        self.pr.update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("landing", []))
        self.pr.update(mergeable="CONFLICTING")
        self.check()
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha, ticket.landing_base), ("landing_retry", self.head, base))
        self.assertIn(base, ticket.notes)
        self.assertIn("task.txt", ticket.notes.splitlines())

    def test_dirty_pull_waits_for_active_ci_before_retrying(self):
        self.move_base()
        self.pr.update(mergeStateStatus="DIRTY")
        for status in ("queued", "in_progress"):
            self.runs(run(self.head, status=status, conclusion=None))
            self.check()
            self.assertEqual(self.ticket().state, "landing")
        self.runs(run(self.head, conclusion="success"))
        self.check()
        self.assertEqual(self.ticket().state, "landing_retry")
