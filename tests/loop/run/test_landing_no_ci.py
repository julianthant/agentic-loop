from unittest.mock import patch

from fleet.loop.run import landing, rounds
from fleet.loop.run.inputs import read_ticket

from .test_landing import LandingCase
from .test_rounds import BRANCH, run


class LandingFlagsCase(LandingCase):
    def flags(self, state):
        ticket, _ = read_ticket(self.tracking.rows[0], self.loop.machine["tiers"])
        return landing.flags(self.loop, self.project, [state], {ticket.issue: ticket})


class LandingWithoutCITest(LandingFlagsCase):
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
        self.assertEqual(self.flags(state), [])
        self.clock.now += 1
        self.check()
        [flag] = self.flags(state)
        self.assertEqual((flag["issue"], flag["condition"]), (1, "landing"))
        self.assertIn("no CI run", flag["reason"])
        self.assertIn(self.head[:10], flag["reason"])

    def test_missing_ci_stays_visible_during_refresh_until_a_run_arrives(self):
        state = self.ticket()
        self.clock.now = state.updated_at + rounds.IDLE_ROUND_SECONDS + 1
        self.check()
        during = []

        def refresh(repo, sha):
            during.extend(self.flags(state))
            return {101: run(sha, status="queued", conclusion=None)}

        self.tracking.commit_runs = refresh
        self.check()
        self.assertTrue(any("no CI run" in flag["reason"] for flag in during))
        self.assertEqual(self.flags(state), [])

    def test_active_ci_does_not_raise_a_missing_run_decision(self):
        self.runs(run(self.head, status="in_progress", conclusion=None))
        self.clock.now += rounds.IDLE_ROUND_SECONDS + 1
        self.check()
        self.assertEqual(self.flags(self.ticket()), [])


class CleanLandingPreviewTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.commit_file(".gitattributes", "CHANGELOG.md merge=union\n")
        self.reviewed = self.commit_file("CHANGELOG.md", "task entry\n")
        self.command("push", "origin", BRANCH)
        self.approve()
        self.pr.update(mergeable="CONFLICTING")
        self.head = self.remote_sha()
        self.runs()

    def advance_changelog(self):
        self.command("switch", "main")
        self.commit_file("CHANGELOG.md", "base entry\n")
        self.command("push", "origin", "main")
        self.command("switch", self.ticket().branch)

    def test_union_merge_returns_to_push_without_ci(self):
        self.advance_changelog()
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("push", []))

    def test_union_merge_returns_to_push_after_green_ci(self):
        self.advance_changelog()
        self.runs(run(self.head, conclusion="success"))
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("push", []))

    def test_unchanged_base_continues_green_ci_handling(self):
        self.runs(run(self.head, conclusion="success"))
        with patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [])), \
                patch("fleet.github.landing.LandingPulls.enable") as enable:
            self.check()
        enable.assert_called_once()
        self.assertEqual(enable.call_args.args[1], self.head)

    def test_unchanged_base_preserves_cancelled_ci(self):
        self.runs(run(self.head, conclusion="cancelled"))
        self.check()
        self.assertEqual(self.ticket().blocked, "Landing CI ended with cancelled.")


class GatedLandingWithoutCITest(LandingFlagsCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows[0]["body"] += "\nGate: `copy proof`\n"
        self.approve()
        self.runs()
        self.assertIn("gate pending: copy proof", self.ticket().blocked)

    def reported_conflict(self, path):
        self.command("switch", "main")
        base = self.commit_file(path, "later change\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        self.pr.update(mergeable="CONFLICTING")
        self.check()
        return base

    def test_conflict_starts_a_resolution_coder_before_the_gate(self):
        base = self.reported_conflict("task.txt")
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.blocked, ticket.landing_base), ("landing_retry", None, base))
        self.assertIn(base, ticket.notes)
        self.assertIn("task.txt", ticket.notes.splitlines())
        self.check()
        [coder] = self.coders()
        self.assertIn("task.txt", coder["brief"])
        self.assertEqual(self.ticket().source, "landing")

    def test_clean_preview_releases_the_pending_gate_for_push(self):
        self.reported_conflict("later.txt")
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.blocked, self.coders()), ("push", None, []))

    def test_missing_ci_is_reported_before_the_gate_can_start(self):
        state = self.ticket()
        self.clock.now = state.updated_at + rounds.IDLE_ROUND_SECONDS + 1
        self.check()
        [flag] = self.flags(state)
        self.assertIn("no CI run", flag["reason"])
        self.assertIn(state.head_sha[:10], flag["reason"])

    def test_gate_handback_keeps_its_hold_when_ci_disappears_and_the_base_conflicts(self):
        head = self.remote_sha()
        self.runs(run(head, conclusion="success", number=102))
        with patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [])):
            for _ in range(4):
                self.check()
        [coder] = self.leases()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.runs()
        self.reported_conflict("task.txt")
        state = self.ticket()
        self.assertEqual(state.state, "landing")
        self.assertIn("gate pending: copy proof", state.blocked)
        self.clock.now = state.updated_at + rounds.IDLE_ROUND_SECONDS + 1
        self.assertEqual(self.flags(state), [])
