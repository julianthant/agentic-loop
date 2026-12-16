import json
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from fleet.github.client import GitHub, GitHubError
from fleet.loop.run.inputs import TrackingClient, TrackingError
from fleet.store import LeaseSession, open_project
from tests.github.fake import FakeGh

from .support import LoopCase, REPO, ROUTE, held_blocker, row

HEAD, OLD = "a" * 40, "b" * 40


class BoardWritesTest(unittest.TestCase):
    def test_migration_confirms_held_before_removing_later_and_preserves_unrelated_labels(self):
        calls = []

        def run(args, payload):
            method, path = args[2:4]
            calls.append((method, path))
            if path.endswith("/issues/1"):
                return FakeGh.reply(0, {"labels": [{"name": "later"}, {"name": "keep"}]})
            if method == "GET":
                return FakeGh.reply(0, {"name": "held"})
            if method == "POST":
                self.assertEqual(json.loads(payload), {"labels": ["held"]})
                return FakeGh.reply(0, [{"name": "held"}] if confirm else [])
            return FakeGh.reply(0, [{"name": "held"}])

        with patch("fleet.loop.run.inputs.GitHub", return_value=GitHub(run)):
            client = TrackingClient("http://tracking.example")
            confirm = False
            with self.assertRaises(GitHubError):
                client.write_labels("org/app", 1, {"held"}, {"later"})
            self.assertEqual(calls[-1], ("POST", "repos/org/app/issues/1/labels"))
            confirm = True
            client.write_labels("org/app", 1, {"held"}, {"later"})
            self.assertEqual(calls[-1], ("DELETE", "repos/org/app/issues/1/labels/later"))

    def test_status_refusal_reaches_the_caller(self):
        def refuse(request, timeout):
            raise HTTPError(request.full_url, 400, "Bad Request", {}, BytesIO(b'{"error":"Unknown option Held"}'))

        with self.assertRaisesRegex(TrackingError, "Unknown option Held"):
            TrackingClient("http://tracking.example", opener=refuse).write_card("org/app", 1, "status", "Held")

    def test_migration_does_not_recreate_a_hold_the_operator_removed(self):
        def run(args, payload):
            self.assertEqual(args[2:4], ["GET", "repos/org/app/issues/1"])
            return FakeGh.reply(0, {"labels": []})

        with patch("fleet.loop.run.inputs.GitHub", return_value=GitHub(run)):
            with self.assertRaisesRegex(GitHubError, "hold changed"):
                TrackingClient("http://tracking.example").write_labels("org/app", 1, {"held"}, {"later"})

    def test_confirmed_labels_bridge_only_the_current_tracking_poll(self):
        from .test_sample_retry import Script, envelope

        row = {"number": 1, "labels": [{"name": "keep", "id": 8}, {"name": "wait:operator"}]}
        first = envelope([row]) | {"last_good_at": 1}
        script = Script([first, first, first, first | {"last_good_at": 2}])
        client = TrackingClient("http://tracking.example", opener=script)
        self.assertEqual(client.issues("org/app"), [row])
        with patch("fleet.loop.run.inputs.update_labels") as update:
            update.side_effect = [GitHubError("failed"), None, None]
            with self.assertRaises(GitHubError):
                client.write_labels("org/app", 1, {"wait:ci"}, {"wait:operator"})
            self.assertEqual(client.issues("org/app"), [row])
            client.write_labels("org/app", 1, {"wait:ci"}, {"wait:operator"})
            client.write_labels("org/app", 1, {"wait:host"}, {"wait:ci"})
        self.assertEqual(client.issues("org/app")[0]["labels"], [{"name": "keep", "id": 8}, {"name": "wait:host"}])
        self.assertEqual(client.issues("org/app"), [row])

    def test_label_write_before_first_issue_list_survives_until_the_next_poll(self):
        from .test_sample_retry import Script, envelope

        first = envelope([{"number": 1, "labels": []}]) | {"last_good_at": 1}
        client = TrackingClient("http://tracking.example", opener=Script([first, first, first | {"last_good_at": 2}]))
        with patch("fleet.loop.run.inputs.update_labels"):
            client.write_labels("org/app", 1, {"wait:ci"}, set())
        for _ in range(2):
            self.assertEqual(client.issues("org/app")[0]["labels"], [{"name": "wait:ci"}])
        self.assertEqual(client.issues("org/app")[0]["labels"], [])


class ActiveReviewTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop.paused = True
        self.tracking.branch_heads = {"task/a": HEAD}
        self.tracking.pull_requests = {
            str(number): {"number": number, "state": state,
                          "head": {"ref": branch, "sha": sha, "repo": {"full_name": source}}}
            for number, state, branch, sha, source in (
                (90, "open", "task/a", HEAD, REPO), (91, "open", "task/b", HEAD, REPO),
                (92, "open", "task/a", HEAD, "fork/example-app"), (93, "closed", "task/a", OLD, REPO),
                (94, "closed", "task/a", HEAD, REPO), (95, "open", "task/a", OLD, REPO))}
        self.open_lease(age=60)
        self.record("coder", turn=self.turn("idle"))

    def turn(self, phase="generating", at=None, tools=None):
        return {"phase": phase, "at": self.clock.now if at is None else at, "tools": tools or {}}

    def record(self, role, **harness):
        with open_project(self.project.database) as store:
            lease = next(item for item in store.list_leases() if item.role == role)
            store.record_harness(lease, {"observed_at": self.clock.now} | harness)

    def review(self, *, stage="Reviewing", commit=HEAD, **harness):
        self.leave()
        session = LeaseSession("ctx_review", "term_review", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_lease(1, "reviewer", repository=REPO, stage=stage, session=session, commit=commit)
        self.record("reviewer", **(harness or {"turn": self.turn()}))

    def leave(self):
        with open_project(self.project.database) as store:
            for lease in store.list_leases():
                if lease.role == "reviewer":
                    store.delete_lease(1, "reviewer", session=lease.session)

    def waiting(self, step="Waiting on: review", **fields):
        ticket = row(1, "Waiting") | {"labels": [{"name": "keep"}, {"name": "wait:evidence"}]} | fields
        ticket["card"]["step"] = {"text": step}
        self.tracking.rows = [ticket]
        return ticket

    def assertBoard(self, ticket, status, wait=None):
        self.check()
        self.assertEqual(ticket["card"]["status"]["name"], status)
        self.assertEqual([item["name"] for item in ticket["labels"] if item["name"].startswith("wait:")],
                         [wait] if wait else [])

    def test_a_live_review_is_active_until_the_reviewer_leaves_and_writes_once(self):
        for step in ("Waiting on: review", "`Waiting on: review`", "Waiting on: reviewer",
                     f"Waiting on: review of {HEAD[:7]}; task CI is green", "Waiting on: review of #1 in PR #90"):
            with self.subTest(step=step):
                self.leave()
                ticket = self.waiting(step)
                self.assertBoard(ticket, "Waiting", "wait:evidence")
                self.review()
                self.tracking.cards.clear()
                self.assertBoard(ticket, "Active")
                self.assertIn({"name": "keep"}, ticket["labels"])
                with patch.object(self.tracking, "write_labels") as write:
                    self.assertBoard(ticket, "Active")
                    write.assert_not_called()
                self.assertEqual(self.tracking.cards, [(1, "status", "Active")])
                self.leave()
                self.assertBoard(ticket, "Waiting", "wait:evidence")

    def test_only_a_working_reviewer_on_the_current_head_proves_a_review(self):
        now = self.clock.now
        for name, lease in {
            "unobserved": {"observed_at": now},
            "first turn pending": {"managed": True, "liveness": "live"},
            "idle": {"turn": self.turn("idle")},
            "stale turn": {"turn": self.turn(at=now - 3600)},
            "hung tool": {"turn": self.turn(tools={"call": now - 1})},
            "dead": {"turn": self.turn(), "liveness": "dead"},
            "exited": {"turn": self.turn(), "confirmed_exit": True},
            "old head": {"commit": OLD},
            "no commit": {"commit": None},
            "verdict posted": {"stage": "Verdict"},
        }.items():
            with self.subTest(name):
                self.review(**lease)
                self.assertBoard(self.waiting(), "Waiting", "wait:evidence")
        for name, lease in {"tool": {"turn": self.turn(tools={"call": now + 60})},
                            "no turn reports": {"liveness": "live"}}.items():
            with self.subTest(name):
                self.review(**lease)
                self.assertBoard(self.waiting(), "Active")

    def test_an_open_pull_request_names_the_current_head(self):
        self.review()
        for state, sha, status in (("open", HEAD, "Active"), ("open", OLD, "Waiting"), ("MERGED", OLD, "Active")):
            with self.subTest(state=state, sha=sha):
                ticket = self.waiting(pull_request={"number": 90, "state": state, "head": {"sha": sha}})
                self.assertBoard(ticket, status, "wait:evidence" if status == "Waiting" else None)

    def test_a_pull_request_reference_must_name_the_reviewed_pull_request(self):
        self.review()
        url = "https://github.com/{}/pull/{}".format
        own = ("PR #90", "pull request #90", "PR 90", "#90", f"PR {REPO}#90", url(REPO, 90), f"PR {url(REPO, 90)}/files")
        other = ("PR #91 before #90 can merge", "PR #90 and PR #91", "pull request #91", "PR 91", "PRs #90 and #91",
                 "PR #92", "PR #93 before #90 can merge", "PR #94", "PR #95", "PR other/repo#90", url(REPO, 91), url("other/repo", 90))
        linked = {"number": 90, "state": "open", "head": {"sha": HEAD}}
        for pull in (linked, None):
            for names, status, wait in ((own, "Active", None), (other, "Waiting", "wait:evidence")):
                for name in names:
                    with self.subTest(linked=bool(pull), name=name):
                        ticket = self.waiting(f"Waiting on: review of {name}", pull_request=pull)
                        self.assertBoard(ticket, status, wait)

    def test_a_linked_open_pull_request_excludes_others_from_the_same_branch(self):
        self.review()
        self.tracking.pull_requests["96"] = self.tracking.pull_requests["90"] | {"number": 96}
        linked = {"number": 90, "state": "open", "head": {"sha": HEAD}}
        self.assertBoard(self.waiting("Waiting on: review of PR #96", pull_request=linked), "Waiting", "wait:evidence")

    def test_a_linked_open_pull_request_without_a_head_leaves_the_wait(self):
        self.review()
        for repository in ("other/repo", REPO):
            linked = {"number": 90, "state": "OPEN", "repository": {"nameWithOwner": repository}}
            for step in ("Waiting on: review", f"Waiting on: review of PR {repository}#90", "Waiting on: review of PR #90"):
                with self.subTest(repository=repository, step=step):
                    self.assertBoard(self.waiting(step, pull_request=linked), "Waiting", "wait:evidence")

    def test_other_waits_and_holds_survive_a_live_review(self):
        self.review()
        for step, wait in (("Waiting on: operator", "wait:operator"), ("Waiting on: issue:2", "wait:ticket"),
                           ("Waiting on: ci", "wait:ci"), ("Waiting on: review-policy text", "wait:evidence"),
                           ("Waiting on: review, then the operator decides", "wait:evidence"),
                           ("Waiting on: review of #2", "wait:evidence"),
                           ("Waiting on: review after other/repo#1", "wait:evidence")):
            with self.subTest(step=step):
                self.assertBoard(self.waiting(step), "Waiting", wait)
        self.assertBoard(self.waiting(labels=[{"name": "held"}]), "Held")
        ticket = self.waiting(blocked_by=[{"number": 2, "state": "OPEN"}])
        self.tracking.rows.append(held_blocker(2))
        self.assertBoard(ticket, "Blocked")
        self.assertBoard(self.waiting(state="closed"), "Done")

    def test_a_review_wait_does_not_hide_an_operator_wait_in_the_other_record(self):
        from .test_actions import seed_round

        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        seed_round(self.project.database, REPO, 1, "coding")
        self.review()
        for blocked, step, status, wait in (
                ("Waiting on: review", "Waiting on: operator", "Waiting", "wait:operator"),
                ("Waiting on: operator", "Waiting on: review", "Waiting", "wait:operator"),
                ("Waiting on: review", "Waiting on: review", "Active", None)):
            with self.subTest(blocked=blocked, step=step):
                with open_project(self.project.database) as store, store._transaction():
                    store._connection.execute("UPDATE tickets SET blocked = ? WHERE issue = 1", (blocked,))
                self.assertBoard(self.waiting(step), status, wait)

    def test_an_unreadable_head_keeps_the_last_status(self):
        self.review()
        ticket = self.waiting()
        with patch.object(self.tracking, "heads", side_effect=TrackingError("heads are stale")):
            self.check()
        self.assertEqual(self.tracking.cards, [])
        self.assertTrue(any("heads are stale" in line for line in self.logs))
        self.assertBoard(ticket, "Active")
