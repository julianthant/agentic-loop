from contextlib import nullcontext
from unittest.mock import patch

from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.settlement import fresh_head
from fleet.tracking.poller import Poller
from fleet.tracking.poller.deadline import UNBOUNDED
from tests.tracking.poller.test_poller import PROJECT, Clock, FakeGitHub

from .support import REPO
from .test_batch_red import NO_RUNNER
from .test_batch_required import BatchRequiredCase
from .test_rounds import BRANCH

MOVED = "f" * 40


class BatchConfirmTest(BatchRequiredCase):
    def heads(self, branch, value, after=0):
        reads = []

        def read(repo, name):
            if name == branch:
                reads.append(name)
                if len(reads) > after:
                    return value
            return fresh_head(repo, name)

        return patch("fleet.loop.run.batch_landing.fresh_head", side_effect=read)

    def gaps(self, batch):
        green = self.tracking.workflow_runs | {"201": self.batch_run(batch, 201, run_attempt=2)}
        for member in batch["members"]:
            for value in (MOVED, None):
                yield f"{member['branch']} {value}", self.heads(member["branch"], value)
        for value in (MOVED, None):
            yield f"base {value}", self.heads("main", value, after=1)
        yield "new attempt", patch.object(self.tracking, "fresh_runs", return_value=green)
        yield "no run", patch.object(self.tracking, "fresh_runs", return_value={})
        yield "unavailable runs", patch.object(self.tracking, "fresh_runs", side_effect=TrackingError("down"))
        yield "newer poll", patch.object(self.tracking, "runs", return_value=green)
        yield "unavailable poll", patch.object(self.tracking, "runs", side_effect=TrackingError("down"))

    def hold_every_gap(self, *steps, cut=None, **job):
        with cut or nullcontext():
            batch = self.publish()
        sample = self.batch_run(batch, 201, conclusion="failure")
        self.tracking.workflow_runs["201"] = sample
        self.job_rows[201] = [self.job(sample, *steps, **job)]
        self.step("checking")
        for name, gap in self.gaps(batch):
            with self.subTest(gap=name), gap:
                self.assert_untouched(batch, self.step(), stage="checking")
                self.assertEqual(self.coders(), [])
        return batch, self.step()

    def test_metadata_receipt_needs_current_evidence(self):
        self.add_members(2)
        _, held = self.hold_every_gap(name="PR metadata")
        self.assertEqual(held["receipts"]["metadata_runs"], [201])
        self.assertEqual(self.step(), held)

    def test_retry_reservation_needs_current_evidence(self):
        self.add_members(2)
        _, held = self.hold_every_gap(*NO_RUNNER)
        self.assertEqual(held["receipts"]["rerun"]["run"], 201)
        self.assertEqual(self.step(), held)
        self.reruns.assert_called_once_with(REPO, 201)

    def test_split_needs_current_evidence(self):
        self.add_members(2)
        batch, split = self.hold_every_gap()
        self.assertEqual((split["generation"], self.issues(split), self.pending(split)), (batch["generation"] + 1, [2], [[1]]))

    def test_operator_failure_needs_current_evidence(self):
        head = self.add_operator()
        _, held = self.hold_every_gap(cut=patch.dict(self.row, labels=[{"name": "held"}]))
        self.assertEqual((held["stage"], held["receipts"]["operator_failures"]), ("operator", {"22": head}))
        self.assertEqual(self.step(), held)

    def test_coder_return_needs_current_evidence(self):
        _, returned = self.hold_every_gap()
        self.assertEqual(returned["stage"], "returned")
        state = self.store.ticket_round(REPO, 1)
        self.assertEqual((state.state, state.ci_rounds), ("landing_retry", 1))
        self.assertIsNone(self.step())
        self.assertEqual(self.store.ticket_round(REPO, 1), state)

    def test_head_or_base_that_moves_while_logs_are_read_returns_no_ticket(self):
        batch, report = self.publish(), self.tracking.ci_errors
        sample = self.batch_run(batch, 201, conclusion="failure")
        self.tracking.workflow_runs["201"] = sample
        self.job_rows[201] = [self.job(sample)]
        self.step("checking")
        for branch in (BRANCH, "main"):
            for value in (MOVED, None):
                moved = []

                def read(repo, name):
                    return value if moved and name == branch else fresh_head(repo, name)

                def errors(*args):
                    moved.append(branch)
                    return report(*args)

                with (self.subTest(branch=branch, value=value), patch.object(self.tracking, "ci_errors", errors),
                      patch("fleet.loop.run.batch_landing.fresh_head", side_effect=read)):
                    self.assert_untouched(batch, self.step(), stage="checking")
                    self.assertEqual(moved, [branch])
        self.assertEqual(self.step()["stage"], "returned")
        self.assertEqual(self.store.ticket_round(REPO, 1).ci_rounds, 1)

    def use_poller(self, batch):
        self.ticks, self.github = Clock(), FakeGitHub()
        poller = Poller([PROJECT | {"repository": REPO}], self.github, clock=self.ticks)

        def data(sample):
            if sample["error"] or sample["stale"]:
                raise TrackingError("no fresh sample")
            return sample["data"]

        self.tracking.commit_runs = lambda repo, sha: data(poller.commit_runs(repo, sha, UNBOUNDED))
        self.tracking.fresh_runs = lambda repo, sha: data(poller.commit_runs(repo, sha, UNBOUNDED, refresh=True))
        self.tracking.runs = lambda repo: data(poller.snapshot(repo)["runs"])
        self.feed = f"/repos/{REPO}/actions/runs?per_page=100&page=1"
        self.commit = f"{self.feed}&head_sha={batch['built_head']}"
        return poller

    def serve(self, path, *runs):
        tag = '"' + "-".join(f"{run['id']}.{run['run_attempt']}" for run in runs) + '"'
        self.github.serve(path, {"workflow_runs": list(runs)}, tag)

    def turn_green_inside_the_interval(self, batch, *before, red, step):
        green = red | {"run_attempt": 2, "conclusion": "success"}
        poller, report = self.use_poller(batch), self.tracking.ci_errors
        self.serve(self.feed, *before, red)
        self.serve(self.commit, *before, red)
        poller.poll()
        self.ticks.now += 2
        reads = []

        def errors(*args):
            if not reads:
                self.ticks.now += 1
                self.serve(self.feed, *before, green)
                poller.poll()
            reads.append(args)
            return report(*args)

        self.tracking.ci_errors = errors
        if batch["run"] is None:
            self.step("checking")
        held = step()
        self.assertEqual(len(reads), 1)
        self.assertEqual(held["blockers"], ["The batch checks changed while Fleet read their evidence."])
        self.assertEqual(self.coders(), [])
        self.serve(self.commit, *before, green)
        return held, step

    def test_batch_run_seen_green_by_a_newer_poll_beats_the_cached_failure(self):
        batch = self.publish()
        red = self.batch_run(batch, 201, conclusion="failure")
        self.job_rows[201] = [self.job(red)]
        held, step = self.turn_green_inside_the_interval(batch, red=red, step=self.step)
        self.assert_untouched(batch, held, stage="checking")
        self.ticks.now += 1
        for _ in range(4):
            if (held := step())["stage"] == "tested":
                break
        self.assertEqual((held["stage"], held["run"]["attempt"], held["receipts"]), ("tested", 2, batch["receipts"]))
        self.assertEqual(self.store.ticket_round(REPO, 1).state, "push")

    def test_required_run_seen_green_by_a_newer_poll_beats_the_cached_failure(self):
        self.green_batch()
        batch = self.store.landing_batch()
        row = self.fail_required(batch, 202)
        red, passed = self.tracking.workflow_runs["202"], self.tracking.workflow_runs["201"]
        held, step = self.turn_green_inside_the_interval(batch, passed, red=red, step=lambda: self.step_required(row))
        self.assert_untouched(batch, held)
        self.ticks.now += 1
        for _ in range(3):
            self.assert_untouched(batch, step())
