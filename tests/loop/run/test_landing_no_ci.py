from fleet.loop.run import landing, rounds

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

    def test_idle_landing_flags_missing_ci_even_without_a_conflict(self):
        self.pr.update(mergeable="MERGEABLE")
        self.runs(run(self.reviewed), run(self.head, path=".github/workflows/other.yml", number=102))
        state = self.ticket()
        self.clock.now = state.updated_at + rounds.IDLE_ROUND_SECONDS
        self.check()
        self.assertEqual(landing.flags(self.loop, self.project, [state]), [])
        self.clock.now += 1
        self.check()
        [flag] = landing.flags(self.loop, self.project, [state])
        self.assertEqual((flag["issue"], flag["condition"]), (1, "landing"))
        self.assertIn("no CI run", flag["reason"])
        self.assertIn(self.head[:10], flag["reason"])

    def test_active_ci_does_not_raise_a_missing_run_decision(self):
        self.runs(run(self.head, status="in_progress", conclusion=None))
        self.clock.now += rounds.IDLE_ROUND_SECONDS + 1
        self.check()
        self.assertEqual(landing.flags(self.loop, self.project, [self.ticket()]), [])
