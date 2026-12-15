from dataclasses import replace
from unittest.mock import patch

from fleet.github.batch import publish_batch
from fleet.github.client import GitHubError
from fleet.loop.run.batch_landing import advance
from fleet.store import open_project

from tests.config import write_workflows

from .support import REPO
from .test_batch_admission import BatchAdmissionCase
from .test_rounds import BRANCH, run

PREFIX = "landing/batch/"
DRIFT = "The configured base branch or batch workflow changed after the cut."


class BatchLandingCase(BatchAdmissionCase):
    def setUp(self):
        self.batch_pulls = []
        self.posts = 0
        self.lose_open_reply = False
        super().setUp()
        self.configure(f'landing_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n')

    def configure(self, keys):
        write_workflows(self.project.root, "ci.yml", "batch.yml")
        path = self.project.root / "fleet.toml"
        self.serial = getattr(self, "serial", path.read_text(encoding="utf-8"))
        path.write_text(keys + self.serial, encoding="utf-8")

    def github_query(self, query, variables):
        if variables.get("branch", "").startswith(PREFIX):
            nodes = [{"headRefOid": self.remote_sha(variables["branch"])} | pull for pull in self.batch_pulls]
            return {"repository": {"pullRequests": {"nodes": nodes}}}
        return super().github_query(query, variables)

    def github_rest(self, method, path, fields):
        if method != "POST" or not fields.get("head", "").startswith(PREFIX):
            return super().github_rest(method, path, fields)
        self.posts += 1
        self.batch_pulls.append(self.batch_pull(fields))
        if self.lose_open_reply:
            raise GitHubError("lost reply")
        return self.batch_pulls[-1]

    def batch_pull(self, fields, number=40):
        self.opened = fields
        return {"number": number, "id": f"PR_{number}", "state": "OPEN", "isDraft": fields["draft"],
                "title": fields["title"], "body": fields["body"], "headRefName": fields["head"],
                "baseRefName": fields["base"], "autoMergeRequest": None, "headRepository": {"nameWithOwner": REPO}}

    def step(self, stage=None):
        advance(self.loop, self.project)
        batch = self.store.landing_batch()
        if stage:
            self.assertEqual((batch["stage"], batch["blockers"]), (stage, []))
        return batch

    def reach(self, stage):
        for name in ("reserved", "admitted", "built", "published", "checking"):
            batch = self.step(name)
            if name == stage:
                return batch

    def batch_refs(self):
        return self.command("for-each-ref", "--format=%(objectname) %(refname)", f"refs/heads/{PREFIX}", path=self.remote)

    def batch_run(self, batch, number=201, **fields):
        return run(batch["built_head"], batch["branch"], "success", number, event="pull_request",
                   path=".github/workflows/batch.yml", repository={"full_name": REPO},
                   head_repository={"full_name": REPO},
                   pull_requests=[{"number": 40, "base": {"ref": "main"}}]) | fields


class BatchLandingTest(BatchLandingCase):
    def test_unconfigured_project_stays_serial(self):
        self.configure("")
        with patch("fleet.loop.run.batch_landing.fresh_head") as read:
            self.assertIsNone(self.step())
            read.assert_not_called()
        self.assertEqual(self.store.landing_slot(), [])

    def test_no_eligible_member_or_a_serial_owner_cuts_nothing(self):
        with patch.dict(self.row, labels=[{"name": "held"}]):
            self.assertIsNone(self.step())
        self.assertEqual(self.store.landing_slot(), [])
        self.assertTrue(self.store.take_landing_slot(self.ticket()))
        self.assertIsNone(self.step())
        self.assertEqual(self.store.landing_slot(), [(REPO, 1, True)])

    def test_ordered_pair_publishes_one_generation_branch_and_one_draft(self):
        self.add_second_member()
        batch = self.reach("built")
        heads = [member["head"] for member in batch["members"]]
        self.assertEqual([member["issue"] for member in batch["members"]], [2, 1])
        self.assertTrue(batch["branch"].startswith(f"{PREFIX}{batch['generation']}-"))
        self.assertEqual(self.batch_refs(), "")
        batch = self.step("published")
        self.assertEqual(self.batch_refs(), f"{batch['built_head']} refs/heads/{batch['branch']}")
        self.assertEqual(batch["receipts"], {"push": batch["built_head"]})
        head = batch["built_head"]
        self.assertEqual(self.command("rev-parse", f"{head}^2", f"{head}^1^2", f"{head}^1^1", path=self.remote).split(),
                         [heads[1], heads[0], self.base])
        batch = self.step("checking")
        self.assertEqual(batch["pull"], {"number": 40, "node": "PR_40"})
        self.assertEqual((self.opened["head"], self.opened["base"], self.opened["draft"]), (batch["branch"], "main", True))
        self.assertNotIn("Closes", self.opened["body"])
        self.step("checking")
        self.assertEqual(self.posts, 1)

    def test_generations_never_share_a_branch(self):
        first = self.reach("built")
        self.assertTrue(self.store.finish_batch(first))
        second = self.reach("built")
        self.assertEqual(second["built_head"], first["built_head"])
        self.assertNotEqual(second["branch"], first["branch"])

    def test_conflicting_members_publish_nothing(self):
        self.command("switch", "-c", "clash", self.base)
        clash = self.commit_file("task.txt", "a different task\n")
        self.command("push", "origin", "clash")
        self.command("switch", BRANCH)
        batch = self.reach("admitted")
        with self.store._connection as db:
            db.execute("UPDATE landing_batches SET snapshot = json_set(snapshot, '$.base', ?)", (clash,))
        held = self.step()
        self.assertEqual((held["stage"], held["branch"], held["built_head"]), ("admitted", None, None))
        self.assertEqual(held["blockers"], ["#1 conflicts with the base: task.txt"])
        self.assertEqual(held["members"], batch["members"])
        self.assertEqual(self.batch_refs(), "")

    def test_lost_push_reply_is_recovered_without_a_second_push(self):
        self.reach("built")

        def lost(*args):
            publish_batch(*args)
            raise GitHubError("lost reply")

        with patch("fleet.loop.run.batch_landing.publish_batch", side_effect=lost) as push:
            self.step("published")
            self.assertEqual(push.call_count, 1)

    def test_unconfirmed_push_holds_across_restart_then_accepts_only_the_exact_head(self):
        self.reach("built")
        with patch("fleet.loop.run.batch_landing.publish_batch", side_effect=GitHubError("lost")) as push:
            for _ in range(3):
                held = self.step()
                with open_project(self.project.database) as reopened:
                    self.assertEqual(reopened.landing_batch(), held)
            self.assertEqual(push.call_count, 1)
            self.assertEqual((held["stage"], held["operation"]), ("built", {"push": held["branch"]}))
            self.assertIn("not confirmed", held["blockers"][0])
            ref = f"refs/heads/{held['branch']}"
            self.command("update-ref", ref, self.base, path=self.remote)
            self.assertIn("moved", self.step()["blockers"][0])
            self.command("update-ref", "-d", ref, path=self.remote)
            publish_batch(self.project.root, held["branch"], held["built_head"])
            self.assertIsNone(self.step("published")["operation"])
            self.assertEqual(push.call_count, 1)

    def test_lost_open_reply_is_recovered_without_a_second_pull(self):
        self.lose_open_reply = True
        self.reach("checking")
        self.assertEqual(self.posts, 1)

    def test_unlisted_pull_holds_until_it_appears(self):
        self.reach("published")
        self.lose_open_reply = True
        with patch("fleet.github.landing.LandingPulls.listed", return_value=[]):
            for _ in range(2):
                held = self.step()
                self.assertEqual((held["stage"], held["operation"]), ("published", {"open": held["branch"]}))
        self.assertEqual(self.posts, 1)
        self.assertEqual(self.step("checking")["pull"]["number"], 40)
        self.assertEqual(self.posts, 1)

    def test_unreadable_state_never_writes(self):
        self.reach("built")
        with patch("fleet.loop.run.batch_landing.remote_batch_head", side_effect=GitHubError("down")):
            held = self.step()
        self.assertEqual((held["stage"], held["operation"], self.batch_refs()), ("built", None, ""))
        self.assertTrue(held["blockers"])
        self.step("published")
        with patch("fleet.github.landing.LandingPulls.listed", side_effect=GitHubError("down")):
            self.assertTrue(self.step()["blockers"])
        self.assertEqual(self.posts, 0)

    def test_moved_base_member_or_lease_stops_the_next_write(self):
        self.reach("built")
        with patch("fleet.loop.run.batch_landing.fresh_head", return_value="f" * 40):
            self.assertIn("Base moved", self.step()["blockers"][0])
        with self.store._connection as db:
            db.execute("UPDATE tickets SET head_sha = ? WHERE issue = 1", ("e" * 40,))
        self.assertIn("Reserved rounds changed", self.step()["blockers"][0])
        with self.store._connection as db:
            db.execute("UPDATE tickets SET head_sha = ? WHERE issue = 1", (self.reviewed,))
        self.open_lease(age=0)
        held = self.step()
        self.assertIn("Reserved rounds changed", held["blockers"][0])
        self.assertEqual((held["operation"], self.batch_refs()), (None, ""))

    def test_duplicate_closed_moved_or_armed_pull_holds_without_opening_another(self):
        self.reach("published")
        good = self.batch_pull({"draft": True, "title": "t", "body": "b", "base": "main",
                                "head": self.store.landing_batch()["branch"]})
        for pulls in ([good, good | {"number": 41, "id": "PR_41"}], [good | {"state": "CLOSED"}],
                      [good | {"state": "MERGED"}], [good | {"headRefOid": self.base}], [good | {"baseRefName": "other"}],
                      [good | {"autoMergeRequest": {"enabledAt": "today"}}]):
            with self.subTest(pulls=pulls):
                self.batch_pulls = pulls
                held = self.step()
                self.assertEqual((held["stage"], held["pull"]), ("published", None))
                self.assertTrue(held["blockers"])
        self.assertEqual(self.posts, 0)
        self.batch_pulls = [good]
        self.step("checking")
        self.batch_pulls = [good | {"number": 41, "id": "PR_41"}]
        self.assertTrue(self.step()["blockers"])
        self.batch_pulls = []
        self.assertTrue(self.step()["blockers"])
        self.assertEqual(self.posts, 0)

    def test_moved_missing_or_unreadable_branch_opens_no_pull(self):
        batch = self.reach("published")
        ref = f"refs/heads/{batch['branch']}"
        for change in (("update-ref", ref, self.base), ("update-ref", "-d", ref)):
            with self.subTest(change=change):
                self.command(*change, path=self.remote)
                held = self.step()
                self.assertEqual((held["stage"], held["operation"]), ("published", None))
                self.assertEqual(held["blockers"], ["The remote batch branch moved or is missing."])
        self.command("update-ref", ref, batch["built_head"], path=self.remote)
        with patch("fleet.loop.run.batch_landing.remote_batch_head", side_effect=GitHubError("down")):
            held = self.step()
        self.assertEqual((held["stage"], held["operation"]), ("published", None))
        self.assertTrue(held["blockers"])
        self.assertEqual(self.posts, 0)
        self.step("checking")
        self.assertEqual(self.posts, 1)

    def test_changed_base_branch_at_the_same_commit_holds_every_stage(self):
        self.command("push", "origin", f"{self.base}:refs/heads/other")
        project = replace(self.project, base_branch="other")
        keys = f'landing_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n'
        original = self.serial
        for stage in ("reserved", "admitted", "built", "published", "checking"):
            with self.subTest(stage=stage):
                batch, refs, posts = self.step(stage), self.batch_refs(), self.posts
                self.serial = original.replace('base_branch = "main"', 'base_branch = "other"')
                self.configure(keys)
                for restarted in (project, self.project):
                    advance(self.loop, restarted)
                    held = self.store.landing_batch()
                    self.assertEqual(held["blockers"], [DRIFT])
                    self.assertEqual(held | {"blockers": [], "revision": 0}, batch | {"revision": 0})
                self.assertEqual((self.batch_refs(), self.posts), (refs, posts))
                self.serial = original
                self.configure(keys)

    def test_changed_workflow_cannot_replace_the_saved_run(self):
        batch = self.reach("checking")
        first = self.batch_run(batch, status="in_progress", conclusion=None)
        self.runs(first)
        saved = self.step("checking")
        self.configure(f'landing_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "ci.yml"\n')
        self.runs(first, self.batch_run(batch, 300, path=".github/workflows/ci.yml"))
        for _ in range(2):
            held = self.step()
            self.assertEqual((held["stage"], held["run"], held["workflow"]), ("checking", saved["run"], "batch.yml"))
            self.assertEqual(held["blockers"], [DRIFT])
        self.configure(f'landing_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n')
        self.assertEqual(self.step("checking")["run"], saved["run"])

    def test_stale_generation_cannot_record_or_write(self):
        old = self.reach("built")

        def replaced(*args):
            self.assertTrue(self.store.finish_batch(self.store.landing_batch()))
            self.store.start_batch(REPO, self.base, old["members"], "next")
            raise GitHubError("lost")

        with patch("fleet.loop.run.batch_landing.publish_batch", side_effect=replaced):
            current = self.step()
        self.assertEqual((current["generation"], current["stage"], current["revision"]),
                         (old["generation"] + 1, "reserved", 0))
        self.assertEqual(self.store.landing_batch(old["generation"])["operation"], {"push": old["branch"]})

    def test_only_the_intended_run_is_associated(self):
        batch = self.reach("checking")
        good = self.batch_run(batch)
        for change in ({"event": "workflow_dispatch"}, {"event": "push"}, {"path": ".github/workflows/ci.yml"},
                       {"head_sha": self.reviewed}, {"head_branch": BRANCH}, {"repository": {"full_name": "other/app"}},
                       {"head_repository": {"full_name": "other/app"}}, {"pull_requests": []},
                       {"pull_requests": [{"number": 16, "base": {"ref": "main"}}]},
                       {"pull_requests": [{"number": 40, "base": {"ref": "other"}}]}, {"run_attempt": None}):
            with self.subTest(change=change):
                self.runs(good | change)
                self.assertIsNone(self.step("checking")["run"])

    def test_run_identity_is_saved_before_the_batch_is_tested(self):
        batch = self.reach("checking")
        self.runs(self.batch_run(batch, status="in_progress", conclusion=None), self.batch_run(batch, 200))
        saved = self.step("checking")["run"]
        self.assertEqual((saved["id"], saved["attempt"], saved["status"]), (201, 1, "in_progress"))
        self.step("checking")
        self.runs(self.batch_run(batch))
        self.assertEqual(self.step("checking")["run"]["conclusion"], "success")
        tested = self.step("tested")
        self.assertEqual((tested["run"]["id"], tested["built_head"]), (201, batch["built_head"]))
        with patch("fleet.github.landing.LandingPulls.cli") as cli:
            held = self.step()
            self.assertTrue(held["blockers"])
            self.assertEqual(held | {"blockers": [], "revision": tested["revision"]}, tested)
            cli.assert_not_called()

    def test_refresh_without_the_recorded_attempt_holds_and_a_rerun_replaces_it(self):
        batch = self.reach("checking")
        self.runs(self.batch_run(batch, run_attempt=2, conclusion="failure"))
        self.step("checking")
        self.assertEqual(self.step()["blockers"], ["Batch run 201 attempt 2 ended with failure."])
        for runs in ((), (self.batch_run(batch),), (self.batch_run(batch, 200),)):
            with self.subTest(runs=runs):
                self.runs(*runs)
                held = self.step()
                self.assertEqual((held["stage"], held["run"]["id"], held["run"]["attempt"]), ("checking", 201, 2))
                self.assertIn("recorded batch run attempt", held["blockers"][0])
        self.runs(self.batch_run(batch, run_attempt=3))
        self.assertEqual(self.step("checking")["run"]["attempt"], 3)
        self.step("tested")
