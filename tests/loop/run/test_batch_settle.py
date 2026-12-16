from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run import closed

from tests.config import write_workflows

from .test_batch_landing import PREFIX, BatchLandingCase

KEY = "k" * 32


class BatchSettleTest(BatchLandingCase):
    def tested(self):
        batch = self.reach("checking")
        self.sample = self.batch_run(batch)
        self.tracking.workflow_runs["201"] = self.sample
        self.step("checking")
        tested = self.step("tested")
        self.batch_pulls[0].update(isDraft=False, mergeCommit=None, mergeable="MERGEABLE", mergeStateStatus="CLEAN",
                                   baseRefOid=self.base)
        self.required = {"name": "checks", "bucket": "pass", "link": "/actions/runs/201/job/1"}
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [self.required])))
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_contexts", return_value={"checks"}))
        self.cli = self.enterContext(patch("fleet.github.landing.LandingPulls.cli", side_effect=GitHubError("lost")))
        return tested

    def test_rechecks_admission_required_pr_checks_and_extra_attempt(self):
        batch = self.tested()
        extra = self.batch_run(batch, 202, event="workflow_dispatch", path=".github/workflows/package.yml",
                               display_title=f"Package proof {KEY}")
        self.tracking.workflow_runs["202"] = extra
        self.require_package_proof()
        self.store.update_batch(batch, checks={"package.yml": {"ref": batch["branch"], "key": KEY, "id": 202, "attempt": 1}})
        for data, change in ((self.row, {"labels": [{"name": "held"}]}), (self.required, {"bucket": "fail"}),
                             (self.required, {"name": "other"}), (self.required, {"link": "/actions/runs/202/job/2"}),
                             (extra, {"head_sha": self.base}), (extra, {"conclusion": "cancelled"})):
            with self.subTest(change=change), patch.dict(data, change):
                self.assertTrue(self.step()["blockers"])
                self.cli.assert_not_called()
        self.assertEqual(self.step()["stage"], "merging")
        self.cli.assert_called_once_with("merge", 40, "--merge", "--match-head-commit", batch["built_head"])

    def require_package_proof(self):
        write_workflows(self.project.root, "package.yml")
        self.configure(f'landing_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n'
                       'landing_batch_extra_workflows = { "package.yml" = ["task.txt"] }\n')

    def test_newer_extra_attempt_returns_to_checking_and_cannot_use_the_pinned_green(self):
        batch = self.tested()
        extra = self.batch_run(batch, 202, event="workflow_dispatch", path=".github/workflows/package.yml",
                               display_title=f"Package proof {KEY}")
        self.tracking.workflow_runs["202"] = extra
        self.require_package_proof()
        self.store.update_batch(batch, checks={"package.yml": {"ref": batch["branch"], "key": KEY, "id": 202, "attempt": 1}})
        extra.update(run_attempt=2, status="in_progress", conclusion=None)
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["attempt"], 1)
        self.cli.assert_not_called()
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["attempt"], 2)
        extra.update(status="completed", conclusion="success")
        self.step("tested")
        self.assertEqual(self.step()["stage"], "merging")

    def test_base_movement_discards_run_and_rebuilds_in_new_generation(self):
        old = self.tested()
        self.command("switch", "main")
        base = self.commit_file("new.txt", "another change")
        self.command("push", "origin", "main")
        self.command("switch", old["members"][0]["branch"])
        new = self.step("reserved")
        self.assertEqual((new["base"], new["members"], new["run"]), (base, old["members"], None))
        self.assertGreater(new["generation"], old["generation"])
        retired = self.store.landing_batch(old["generation"])
        self.assertEqual(retired["receipts"]["cleanup"], {"branch": old["branch"], "head": old["built_head"], "pull": 40})
        self.step("admitted")
        built = self.step("built")
        self.assertNotEqual(built["built_head"], old["built_head"])
        self.assertEqual(self.command("rev-parse", built["built_head"] + "^1", path=self.project.root), base)
        self.cli.assert_not_called()

    def receipt(self, batch, *, wrong_tree=False):
        head = batch["built_head"]
        tree = (self.base if wrong_tree else head) + "^{tree}"
        sha = self.command("-c", "user.name=Fleet", "-c", "user.email=fleet@localhost", "commit-tree", tree,
                           "-p", self.base, "-p", head, "-m", "Batch merge", path=self.remote)
        self.command("update-ref", "refs/heads/main", sha, path=self.remote)
        self.batch_pulls[0].update(state="MERGED", mergeCommit={"oid": sha})
        return sha

    def test_late_merge_after_open_readback_requires_the_exact_tree_and_parents(self):
        batch = self.tested()
        self.step()
        self.assertIsNone(self.step("tested")["operation"])
        self.receipt(batch, wrong_tree=True)
        self.assertTrue(self.step()["blockers"])
        self.assertEqual(self.row["state"], "open")
        sha = self.receipt(batch)
        merged = self.step("merged")
        self.assertEqual(merged["receipts"]["merge"], sha)
        self.assertNotEqual(sha, batch["built_head"])
        self.assertEqual(self.cli.call_count, 1)

    def merge_pair(self):
        self.add_second_member()
        batch = self.tested()
        self.step()
        self.receipt(batch)
        self.step("merged")
        self.members_by_branch = {
            m["branch"]: dict(headRefName=m["branch"], headRefOid=m["head"], baseRefName="main",
                              number=m["pull"], id=m["node"], state="OPEN", headRepository=self.pr["headRepository"])
            for m in batch["members"]}
        self.member_writes = []
        return batch

    def github_query(self, query, variables):
        if pull := getattr(self, "members_by_branch", {}).get(variables.get("branch")):
            return {"repository": {"pullRequests": {"nodes": [pull]}}}
        return super().github_query(query, variables)

    def github_rest(self, method, path, fields):
        if method == "PATCH" and fields == {"state": "closed"}:
            self.member_writes.append(path)
            number = int(path.split("/")[-1])
            if "/issues/" in path:
                target = self.tracking.issue(None, number)
                target.update(state="closed")
            else:
                target = next(p for p in self.members_by_branch.values() if p["number"] == number)
                target.update(state="CLOSED")
            return target
        return super().github_rest(method, path, fields)

    def test_changed_member_is_quarantined_and_independent_ticket_finishes(self):
        batch = self.merge_pair()
        self.command("update-ref", "refs/heads/task/b", self.base, path=self.remote)
        with patch("fleet.finish.owned.remove_one") as remove:
            for _ in range(2):
                held = self.step()
            self.assertIn("quarantined", " ".join(held["blockers"]))
            self.assertTrue(all(call.args[2].issue == 1 for call in remove.call_args_list))
        self.assertEqual(self.remote_sha("task/b"), self.base)
        self.assertEqual(self.tracking.rows[1]["state"], "open")
        self.assertEqual(self.row["card"]["status"]["name"], "Done")
        self.assertEqual(self.member_writes, [f"repos/{batch['repository']}/pulls/16",
                                              f"repos/{batch['repository']}/issues/1"])
        self.assertEqual(list(self.store.ticket_rounds(batch["repository"])), [2])

    def test_partial_cleanup_survives_restart_and_does_not_replay_completed_members(self):
        batch = self.merge_pair()

        def partial(project, orca, row, branch, head):
            if row.issue == 2 and row.kind == "remote_branch":
                raise GitHubError("temporarily unavailable")

        with patch("fleet.finish.owned.remove_one", side_effect=partial):
            self.assertTrue(self.step()["blockers"])
        self.assertEqual(self.store.owned(1), [])
        [proof] = [item for item in self.store.owned(2) if item.kind == "pr"]
        self.assertEqual((proof.identity, proof.detail, proof.head), ("40", "task/b", batch["members"][0]["head"]))
        self.assertEqual(self.store.ticket_rounds(batch["repository"]), {})
        with patch("fleet.finish.owned.remove_one") as retry:
            self.assertIsNone(self.step())
            self.assertEqual([call.args[2].issue for call in retry.call_args_list], [2])
        self.assertEqual(len(self.member_writes), 4)
        self.assertEqual(self.cli.call_count, 1)
        finished = self.store.landing_batch(batch["generation"])
        self.assertEqual(finished["receipts"]["cleanup"], {"branch": batch["branch"], "head": batch["built_head"]})

    def test_unproved_member_ancestry_does_not_block_the_other_member(self):
        batch = self.merge_pair()
        with patch("fleet.loop.run.batch_settle.contains_member", side_effect=[False, True]), \
                patch("fleet.finish.owned.remove_one"):
            held = self.step()
        self.assertEqual(held["receipts"]["members"], {"17": "quarantined", "16": "done"})
        self.assertEqual(list(self.store.ticket_rounds(batch["repository"])), [2])

    def test_retry_ready_after_draft_readback_and_wait_for_configured_proof(self):
        self.tested()
        self.batch_pulls[0]["isDraft"] = True
        self.step()
        self.step()
        self.cli.assert_called_once_with("ready", 40)
        self.step()
        self.assertEqual(self.cli.call_count, 2)
        self.batch_pulls[0]["isDraft"] = False
        self.step("tested")
        self.require_package_proof()
        self.assertEqual(self.step("checking")["checks"], {})
        self.assertEqual([c.args for c in self.cli.call_args_list], [("ready", 40)] * 2)

    def test_lost_issue_close_reply_reconciles_without_a_duplicate_close(self):
        batch = self.merge_pair()
        write = self.github_rest

        def lose(method, path, fields):
            response = write(method, path, fields)
            if path.endswith("/issues/2"):
                raise GitHubError("reply lost")
            return response

        with patch("fleet.github.client.GitHub.rest", side_effect=lose), patch("fleet.finish.owned.remove_one"):
            self.assertTrue(self.step()["blockers"])
            self.assertEqual(list(self.store.ticket_rounds(batch["repository"])), [2])
            self.assertIsNone(self.step())
        self.assertEqual(len(self.member_writes), 4)

    def test_new_attempt_goes_back_through_checking_and_cannot_use_previous_green(self):
        self.tested()
        self.sample.update(run_attempt=2, status="in_progress", conclusion=None)
        self.assertEqual(self.step()["stage"], "checking")
        self.cli.assert_not_called()
        self.sample.update(status="completed", conclusion="success")
        self.step("checking")
        self.assertEqual(self.step("tested")["run"]["attempt"], 2)
        self.assertEqual(self.step()["stage"], "merging")

    def test_changed_base_while_ready_is_in_flight_rebuilds_after_readback(self):
        batch = self.tested()
        self.batch_pulls[0]["isDraft"] = True
        self.step()
        self.command("update-ref", "refs/heads/main", self.reviewed, path=self.remote)
        self.batch_pulls[0].update(isDraft=False, baseRefOid=self.reviewed)
        self.step()
        new = self.step("reserved")
        self.assertGreater(new["generation"], batch["generation"])
        self.cli.assert_called_once_with("ready", 40)

    def test_closed_pass_already_settled_round_before_card_and_cleanup(self):
        batch = self.merge_pair()
        repo = batch["repository"]
        self.members_by_branch["task/b"]["state"] = "MERGED"
        pull = dict(number=17, state="MERGED", base={"ref": "main"},
                    head={"ref": "task/b", "sha": batch["members"][0]["head"], "repo": {"full_name": repo}})
        self.tracking.pull_requests["17"] = pull
        row = self.tracking.issue(repo, 2)
        row.update(state="closed", pull_request=pull)
        with patch.object(closed, "finish_closed"):
            closed.reconcile(self.project, 2, self.jobs, self.tracking, self.orcas, self.loop._down, {}, {}, self.loop.log,
                             accounts=self.loop.machine["accounts"], check_store=self.accounts, now=self.clock(),
                             retry=False, reasons={})
        self.assertIsNone(self.store.ticket_round(repo, 2))
        self.assertTrue(self.store.owned(2))
        with patch("fleet.finish.owned.remove_one"):
            self.assertIsNone(self.step())
        self.assertEqual(row["card"]["status"]["name"], "Done")
        self.assertEqual(self.store.owned(2), [])
        self.assertEqual(len(self.member_writes), 2)

    def test_round_hold_and_pending_control_retry_after_release(self):
        batch = self.merge_pair()
        state = self.store.ticket_round(batch["repository"], 2)
        self.store.hold_round(state, "paused")
        with patch("fleet.finish.owned.remove_one"):
            self.assertTrue(self.step()["blockers"])
            self.store.hold_round(state, None, replace="paused")
            op = self.store.begin_operator_hold(2)
            self.assertTrue(self.step()["blockers"])
            self.assertEqual(self.members_by_branch["task/b"]["state"], "OPEN")
            self.assertEqual(self.row["state"], "closed")
            self.store.settle_hold(2, op, False)
            self.assertIsNone(self.step())
        self.assertEqual(len(self.member_writes), 4)

    def test_refused_merge_requires_exact_open_readback_and_fresh_checks(self):
        batch = self.tested()
        self.step()
        for change in ({"id": "other"}, {"headRefOid": self.base}, {"state": "CLOSED"},
                       {"mergeCommit": {"oid": self.base}}):
            with patch.dict(self.batch_pulls[0], change):
                self.assertEqual(self.step()["stage"], "merging")
        self.assertIsNone(self.step("tested")["operation"])
        with patch.dict(self.required, bucket="fail"):
            self.assertTrue(self.step()["blockers"])
        self.assertEqual(self.cli.call_count, 1)
        self.step()
        self.assertEqual(self.cli.call_count, 2)
        self.receipt(batch)
        self.step("merged")

    def test_refused_merge_then_moved_base_rebuilds_before_retry(self):
        batch = self.tested()
        self.step()
        self.command("update-ref", "refs/heads/main", self.reviewed, path=self.remote)
        self.batch_pulls[0].update(baseRefOid=self.reviewed)
        self.step("tested")
        new = self.step("reserved")
        self.assertGreater(new["generation"], batch["generation"])
        self.assertEqual((new["base"], new["run"]), (self.reviewed, None))
        self.assertEqual(self.cli.call_count, 1)
