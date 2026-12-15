import json
from contextlib import nullcontext
from io import BytesIO
from unittest.mock import patch

from fleet.loop.run.inputs import TrackingClient, TrackingError
from fleet.loop.run.settlement import fresh_head
from fleet.tracking.poller import Poller
from fleet.tracking.poller.deadline import UNBOUNDED
from tests.tracking.poller.test_poller import PROJECT, Clock, FakeGitHub

from .support import REPO
from .test_batch_red import NO_RUNNER
from .test_batch_required import BatchRequiredCase
from .test_rounds import BRANCH

MOVED = "f" * 40
CHANGED = "The batch checks changed while Fleet read their evidence."


def client(sample):
    return TrackingClient("http://tracking.example",
                          opener=lambda request, timeout: BytesIO(json.dumps(sample()).encode()))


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
        failed = client(lambda: {"data": self.tracking.workflow_runs, "stale": False, "error": "TimeoutError"})
        yield "failed poll", patch.object(self.tracking, "polled_runs", failed.polled_runs)
        late = self.required_row(204, "package")
        for name, rows in (("pending", (True, [late | {"bucket": "pending"}])), ("red", (False, [late])),
                           ("passing without a run", (False, [late | {"bucket": "pass"}]))):
            yield f"required check {name}", patch("fleet.github.landing.LandingPulls.required_checks",
                                                  side_effect=[(False, []), rows])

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
        self.assertEqual(held["blockers"], [CHANGED])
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

    def test_failed_repository_poll_confirms_no_action_until_it_recovers(self):
        batch = self.publish()
        red = self.batch_run(batch, 201, conclusion="failure")
        self.job_rows[201] = [self.job(red)]
        poller = self.use_poller(batch)
        tracking = client(lambda: poller.snapshot(REPO)["runs"])
        self.tracking.polled_runs = tracking.polled_runs
        self.serve(self.feed, red)
        self.serve(self.commit, red)
        poller.poll()
        self.step("checking")

        def offline(_):
            raise TimeoutError()

        self.github.replies[self.feed] = offline
        self.ticks.now += 5
        poller.poll()
        sample = poller.snapshot(REPO)["runs"]
        self.assertEqual((sample["stale"], sample["error"]), (False, "TimeoutError"))
        self.assertEqual([run["id"] for run in tracking.runs(REPO).values()], [201])
        self.assert_untouched(batch, self.step(), stage="checking")
        self.assertEqual(self.coders(), [])
        self.serve(self.feed, red)
        self.ticks.now += 5
        poller.poll()
        self.assertEqual(self.step()["stage"], "returned")
        self.assertEqual(self.store.ticket_round(REPO, 1).ci_rounds, 1)

    def beside(self, batch, **fields):
        return self.batch_run(batch, 203, path=".github/workflows/other-203.yml", **fields)

    def test_passing_required_check_that_changes_while_logs_are_read_returns_no_ticket(self):
        batch, report = self.green_batch(), self.tracking.ci_errors
        failed, passed = self.fail_required(batch, 202), self.required_row(203, "package", "pass")
        green, red = self.beside(batch), self.beside(batch, run_attempt=2, conclusion="failure")
        running = red | {"status": "in_progress", "conclusion": None}
        newer = self.beside(batch, conclusion="failure") | {"id": 205, "run_number": green["run_number"] + 1}
        relinked = passed | {"link": "/actions/runs/203/job/2032"}
        changes = {"row pending": (True, passed | {"bucket": "pending"}, {"203": running}),
                   "row red": (False, relinked | {"bucket": "fail"}, {"203": red}),
                   "row relinked": (False, relinked, {"203": green}), "row gone": (False, None, {"203": green}),
                   "run red": (False, passed, {"203": red}), "run running": (False, passed, {"203": running}),
                   "run cancelled": (False, passed, {"203": red | {"conclusion": "cancelled"}}),
                   "newer run red": (False, passed, {"203": green, "205": newer}), "run gone": (False, passed, {})}
        known = dict(self.tracking.workflow_runs)
        for name, (pending, row, runs) in changes.items():
            reads = []

            def errors(*args):
                reads.append(args)
                self.required.return_value = pending, [failed, row] if row else [failed]
                self.tracking.workflow_runs = known | runs
                return report(*args)

            with self.subTest(change=name), patch.object(self.tracking, "ci_errors", errors):
                self.tracking.workflow_runs = known | {"203": green}
                held = self.step_required(failed, passed)
                self.assertTrue(reads)
                self.assert_untouched(batch, held)
                self.assertEqual((held["blockers"], self.coders()), ([CHANGED], []))
        self.tracking.workflow_runs = known | {"203": red}
        rows = failed, relinked | {"bucket": "fail"}
        self.assert_untouched(batch, self.step_required(*rows))
        self.job_rows[203] = [self.job(red, id=2032, name="package")]
        returned = self.step_required(*rows)
        self.assertEqual(returned["stage"], "returned")
        self.assertEqual(returned["receipts"]["failure"], {"runs": [[202, 1], [203, 2]], "jobs": ["checks", "package"]})
        self.assertEqual(self.store.ticket_round(REPO, 1).ci_rounds, 1)

    def hold_unproven_pass(self, *steps, carried=False):
        batch = self.green_batch()
        failed, passed = self.fail_required(batch, 202, *steps), self.required_row(203, "package", "pass")
        red = self.beside(batch, run_attempt=2, conclusion="failure")
        self.tracking.workflow_runs["203"] = red
        package, optional = self.job(red, name="package"), self.job(red, id=2032, name="optional")
        green = package | {"conclusion": "success"}
        gaps = {"no jobs": [], "other job": [optional], "failed": [package], "other ID": [green | {"id": 2033}, optional]}
        for change in ({"head_sha": self.base}, {"head_sha": None}, {"run_id": 202}, {"run_attempt": 3}, {"run_attempt": None},
                       {"status": "in_progress"}, {"status": None}):
            gaps[str(change)] = [green | change, optional]
        for name, jobs in gaps.items():
            with self.subTest(gap=name):
                self.job_rows[203] = jobs
                self.assert_untouched(batch, self.step_required(failed, passed))
                self.assertEqual(self.coders(), [])
        self.job_rows[203] = [green | {"run_attempt": 1 if carried else 2}, optional]
        return self.step_required(failed, passed)

    def test_passing_required_row_of_a_red_run_needs_its_own_current_passed_job(self):
        returned = self.hold_unproven_pass()
        self.assertEqual((returned["stage"], returned["receipts"]["failure"]),
                         ("returned", {"runs": [[202, 1]], "jobs": ["checks"]}))
        self.assertEqual(self.store.ticket_round(REPO, 1).ci_rounds, 1)

    def test_retry_beside_a_red_run_needs_the_passed_job_and_accepts_a_carried_pass(self):
        held = self.hold_unproven_pass(*NO_RUNNER, carried=True)
        self.assertEqual((held["stage"], held["receipts"]["rerun"]["run"]), ("tested", 202))
        self.reruns.assert_called_once_with(REPO, 202)
