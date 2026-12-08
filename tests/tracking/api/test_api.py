import json
from tempfile import TemporaryDirectory
from threading import Thread
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.store import LeaseSession, open_project, review_author
from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.api.leases import apply_lease


class FakePoller:
    stage = "Todo"
    requested_revision = 0
    seen_revision = 0

    def invalidate_card(self, repository, number):
        self.requested_revision += 1
        return self.requested_revision

    def snapshot(self, repository):
        issue = {"number": 7, "body": repository, "type": {"name": "Task"}}
        detail = {"cards": [{"id": "card", "stage": {"name": self.stage}}],
                  "card_revision": self.seen_revision}
        return {
            name: {"data": data, "last_good_at": 100, "age_seconds": 0, "stale": False,
                   "error": None}
            for name, data in {
                "issues": {7: issue}, "issue_details": {7: detail},
                "pulls": {}, "runs": {}, "milestones": {}, "heads": {},
            }.items()
        }

    def status(self):
        return {"next_poll_at": {"team/project": 103}, "rest": {"available": 10}}

    def issue(self, repository, number):
        return None

    def comments(self, repository, number):
        return [{"body": "A comment", "id": 1}]


class TrackingHTTPTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.poller = FakePoller()
        self.card_writes = []
        self.tracking = Tracking({
            name: Project(Path(directory.name) / f"{index}.sqlite3")
            for index, name in enumerate(("team/project", "team/other"))
        }, self.poller, card_writer=lambda *args: self.card_writes.append(args),
            accounts_database=Path(directory.name) / "accounts.sqlite3")
        server = make_server(("127.0.0.1", 0), self.tracking)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def request(self, path, body=None, method=None):
        data = None if body is None else json.dumps(body).encode()
        request = Request(self.url + path, data=data, method=method,
                          headers={"Content-Type": "application/json"})
        try:
            response = urlopen(request, timeout=2)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_issues_carry_the_stored_round(self):
        for path in ("/api/issues?repo=team/project", "/api/issues?repo=team/project&number=7"):
            data = self.request(path)[1]["data"]
            self.assertIsNone((data[0] if isinstance(data, list) else data)["round"])
        with open_project(self.tracking.project("team/project").database) as store:
            store.open_lease(7, "coder", repository="team/project", stage="Coding",
                             session=LeaseSession("dispatch", "terminal", "local", "", "codex/model/high", "normal"))
            store.complete_round("team/project", 7, dispatch="dispatch", terminal="terminal",
                                 branch="task/x", worktree="worktree", blocked="No access")
        expected = {"state": "coding", "ci_rounds": 0, "fix_rounds": 0, "blocked": "No access"}
        self.assertEqual(self.request("/api/issues?repo=team/project")[1]["data"][0]["round"], expected)
        self.assertEqual(self.request("/api/issues?repo=team/project&number=7")[1]["data"]["round"], expected)
        self.assertIsNone(self.request("/api/issues?repo=team/other")[1]["data"][0]["round"])

    def test_reads_same_issue_number_in_two_projects_with_comments(self):
        for project in ("project", "other"):
            with self.subTest(project=project):
                repository = f"team/{project}"
                status, issue = self.request(f"/api/issues?repo={repository}&number=7")
                self.assertEqual(status, 200)
                self.assertEqual(issue["data"]["body"], repository)
                self.assertEqual(issue["data"]["type"], {"name": "Task"})
                [listed] = self.request(f"/api/issues?repo={repository}")[1]["data"]
                self.assertEqual(listed["type"], {"name": "Task"})
                self.assertEqual(issue["data"]["comments"], [{"body": "A comment", "id": 1}])
                self.assertEqual(issue["data"]["card"]["stage"], {"name": "Todo"})
                self.assertEqual(issue["data"]["leases"], [])
                self.assertIsNone(issue["data"]["pull_request"])

    def test_unknown_project_and_issue_and_invalid_numbers(self):
        for path, expected, detail in (
            ("/api/issues?repo=team/missing&number=7", 404, "project"),
            ("/api/issues?repo=team/project&number=8", 404, "issue"),
            ("/api/issues?repo=team/project&number=oops", 400, "number"),
            ("/api/issues?repo=team/project&number=7&number=8", 400, "number"),
        ):
            with self.subTest(path=path):
                status, body = self.request(path)
                self.assertEqual(status, expected)
                self.assertIn(detail, body["error"].lower())

    def test_card_write_is_visible_on_stream_and_read_before_poll_then_yields_to_github(self):
        repo = "team/project"
        issue_url = f"/api/issues?repo={repo}&number=7"
        with urlopen(self.url + "/api/events", timeout=2) as stream:
            self.assertEqual(stream.headers["Content-Type"], "text/event-stream")
            self.assertEqual(stream.readline(), b"event: reset\n")
            self.assertEqual(stream.readline(), b"data: {}\n")
            self.assertEqual(stream.readline(), b"\n")
            status, card = self.request(f"/api/cards?repo={repo}&number=7",
                                        {"field": "stage", "value": "Coding"})
            self.assertEqual(status, 200)
            self.assertEqual(card["stage"], {"name": "Coding"})
            while True:
                event = stream.readline()
                data = json.loads(stream.readline().removeprefix(b"data: "))
                self.assertEqual(stream.readline(), b"\n")
                if event == b"event: card\n":
                    break
            self.assertEqual(data, {"repository": repo, "number": 7, "data": card})
            self.assertEqual(self.poller.stage, "Todo")
            self.assertEqual(self.request(issue_url)[1]["data"]["card"], card)
            rows = self.request(f"/api/issues?repo={repo}")[1]["data"]
            self.assertEqual(rows[0]["card"], card)
        self.poller.stage = "Coding"
        self.poller.seen_revision = self.poller.requested_revision
        self.assertEqual(self.request(issue_url)[1]["data"]["card"], card)
        self.poller.stage = "Done"
        self.assertEqual(self.request(issue_url)[1]["data"]["card"]["stage"], {"name": "Done"})
        self.assertEqual(self.card_writes, [("card", "stage", "Coding")])

    def lease_sessions(self):
        coder = {key: f"coder-{key}" for key in ("dispatch", "terminal", "host", "account", "tier")}
        reviewer = {key: f"reviewer-{key}" for key in ("dispatch", "terminal", "host", "account", "tier")}
        return coder | {"route": "codex/sol/high"}, reviewer | {"route": "claude/opus/medium"}

    def author(self, commit):
        with open_project(self.tracking.project("team/project").database) as store:
            return review_author(store, 7, commit)

    def test_an_issue_lists_coder_sessions_and_a_reviewer_row_keeps_its_wire_fields(self):
        url = "/api/leases?repo=team/project&number=7"
        coder, reviewer = self.lease_sessions()
        self.assertEqual(self.request(url, {"role": "coder", "action": "open", "stage": "Coding", "session": coder})[0],
                         200)
        malformed = [self.request(url, {"role": "reviewer", "action": "open", "stage": "Reviewing", "session": reviewer,
                                        **fields})[0]
                     for fields in ({"commit": "a" * 40, "author_route": "coder-route"},
                                    {"commit": "a" * 40, "author_route": "codex/sol"},
                                    {"author_route": "codex/sol/high"})]
        status, row = self.request(url, {"role": "reviewer", "action": "open", "stage": "Reviewing",
                                         "session": reviewer, "commit": "a" * 40, "author_route": "codex/sol/high"})
        replay = {"role": "reviewer", "action": "stage", "stage": "Reviewing", "commit": "a" * 40,
                  "author_route": "codex/sol/high", "dispatch": reviewer["dispatch"], "terminal": reviewer["terminal"]}
        self.assertEqual(self.request(url, replay)[0], 200)
        conflicting = self.request(url, replay | {"author_route": "codex/other/high", "stage": "Fixing"})[0]
        current = next(lease for lease in self.request(url)[1] if lease["role"] == "reviewer")
        self.assertEqual((conflicting, current["stage"], self.author("a" * 40)), (409, "Reviewing", "codex/sol/high"))
        refused = self.request(url, {"role": "coder", "action": "stage", "stage": "Coding", "commit": "a" * 40,
                                     "author_route": "codex/sol/high", "dispatch": "coder-dispatch",
                                     "terminal": "coder-terminal"})[0]

        issue = self.request("/api/issues?repo=team/project&number=7")[1]["data"]

        self.assertEqual(malformed, [400, 400, 400])
        self.assertEqual((status, refused), (200, 400))
        self.assertNotIn("author_route", row)
        self.assertEqual(self.author("a" * 40), "codex/sol/high")
        self.assertEqual([(entry["dispatch"], entry["route"], entry["base"]) for entry in issue["coder_sessions"]],
                         [("coder-dispatch", "codex/sol/high", None)])

    def test_a_reviewer_write_that_fails_keeps_no_author_for_its_head(self):
        url = "/api/leases?repo=team/project&number=7"
        coder, reviewer = self.lease_sessions()
        self.request(url, {"role": "coder", "action": "open", "stage": "Coding", "session": coder})
        self.request(url, {"role": "reviewer", "action": "open", "stage": "Reviewing", "session": reviewer,
                           "commit": "a" * 40, "author_route": "codex/sol/high"})
        conflict = self.request(url, {"role": "reviewer", "action": "open", "stage": "Reviewing",
                                      "session": reviewer | {"dispatch": "other"}, "commit": "b" * 40,
                                      "author_route": "codex/sol/high"})[0]
        owner = {"dispatch": "reviewer-dispatch", "terminal": "reviewer-terminal"}
        with patch("fleet.store.leases.ProjectStore.set_stage", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError), open_project(self.tracking.project("team/project").database) as store:
                apply_lease(store, "team/project", 7, "reviewer", "stage",
                            {"stage": "Reviewing", "commit": "c" * 40, "author_route": "codex/sol/high", **owner})
        leases = self.request(url)[1]

        self.assertEqual(conflict, 409)
        self.assertIsNone(self.author("b" * 40))
        self.assertIsNone(self.author("c" * 40))
        self.assertEqual([row["commit"] for row in leases if row["role"] == "reviewer"], ["a" * 40])
        self.assertEqual(self.author("a" * 40), "codex/sol/high")

    def test_a_reviewer_replacement_moves_session_head_and_author_together(self):
        url = "/api/leases?repo=team/project&number=7"
        coder, reviewer = self.lease_sessions()
        owner = {"dispatch": "coder-dispatch", "terminal": "coder-terminal"}
        self.request(url, {"role": "coder", "action": "open", "stage": "Coding", "session": coder})
        self.request(url, {"role": "reviewer", "action": "open", "stage": "Reviewing", "session": reviewer,
                           "commit": "a" * 40, "author_route": "codex/sol/high", "spawned_by": owner})
        successor = reviewer | {"dispatch": "successor", "terminal": "successor-terminal", "route": "agy/gem/-"}
        replace = {"role": "reviewer", "action": "replace", "dispatch": "reviewer-dispatch",
                   "terminal": "reviewer-terminal", "session": successor, "spawned_by": owner,
                   "stage": "Reviewing", "commit": "b" * 40, "author_route": "claude/opus/medium", "previously": 0}
        partial = self.request(url, {key: value for key, value in replace.items() if key != "author_route"})[0]
        with patch("fleet.store.leases.ProjectStore.replace_session", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError), open_project(self.tracking.project("team/project").database) as store:
                apply_lease(store, "team/project", 7, "reviewer", "replace",
                            replace | {"session": LeaseSession(**successor)})
        [kept] = [row for row in self.request(url)[1] if row["role"] == "reviewer"]
        self.assertIsNone(self.author("b" * 40))
        replaced = self.request(url, replace)[0]
        replayed = self.request(url, replace)[0]
        stage = {"role": "reviewer", "action": "stage", "stage": "Reviewing", "commit": "b" * 40,
                 "author_route": "claude/opus/medium", "dispatch": "successor", "terminal": "successor-terminal"}
        stale = self.request(url, stage | {"dispatch": "reviewer-dispatch", "terminal": "reviewer-terminal"})[0]
        conflicting = self.request(url, stage | {"author_route": "codex/sol/high", "stage": "Fixing"})[0]
        paired = next(row for row in self.request(url)[1] if row["role"] == "reviewer")
        same = self.request(url, stage)[0]
        leases = self.request(url)[1]

        self.assertEqual((partial, replaced, replayed, stale, conflicting, same), (400, 200, 409, 409, 409, 200))
        self.assertEqual((paired["stage"], paired["commit"], paired["restarts"]), ("Reviewing", "b" * 40, 1))
        self.assertEqual((kept["session"]["dispatch"], kept["commit"], kept["restarts"]),
                         ("reviewer-dispatch", "a" * 40, 0))
        [reviewer_row] = [row for row in leases if row["role"] == "reviewer"]
        self.assertEqual((reviewer_row["session"]["dispatch"], reviewer_row["commit"], reviewer_row["restarts"]),
                         ("successor", "b" * 40, 1))
        self.assertEqual((self.author("a" * 40), self.author("b" * 40)), ("codex/sol/high", "claude/opus/medium"))
        [coder_row] = [row for row in leases if row["role"] == "coder"]
        self.assertEqual(sorted(entry["dispatch"] for entry in coder_row["spawned"]), ["reviewer-dispatch", "successor"])

        without_author = replace | {"dispatch": "successor", "terminal": "successor-terminal", "commit": "c" * 40,
                                    "session": reviewer, "author_route": None, "previously": 1}
        self.assertEqual(self.request(url, without_author)[0], 409)
        with open_project(self.tracking.project("team/project").database) as store, store._connection as connection:
            connection.execute("DELETE FROM coder_sessions WHERE issue = 7")
        status, legacy = self.request(url, without_author)
        self.assertEqual(status, 200)
        self.assertEqual((legacy["session"], legacy["commit"], legacy["restarts"]), (reviewer, "c" * 40, 2))
        self.assertIsNone(self.author("c" * 40))

    def test_lease_updates_require_the_current_session_and_survive_a_new_reader(self):
        url = "/api/leases?repo=team/project&number=7"
        session = {key: f"sample-{key}" for key in ("dispatch", "terminal", "host", "account", "route", "tier")}
        owner = {key: session[key] for key in ("dispatch", "terminal")}
        role = {"role": "coder"}
        status, lease = self.request(url, role | {"action": "open", "stage": "Coding", "session": session,
                                                  "commit": "fixture-revision"})
        self.assertEqual(status, 200)
        self.assertEqual(lease["session"], session)
        status, staged = self.request(url, role | {"action": "stage", "stage": "Reviewing"} | owner)
        self.assertEqual(status, 200)
        self.assertEqual(staged["commit"], "fixture-revision")
        self.assertEqual(self.request(url, role | {"action": "prompted"} | owner)[0], 200)
        self.assertEqual(self.request(url, role | {"action": "update"} | owner | {"dispatch": "wrong"})[0], 409)
        status, lease = self.request(url, role | {"action": "update"} | owner)
        self.assertEqual(status, 200)
        self.assertIsNone(lease["prompted_at"])
        event = {"kind": "tool-start", "id": "remote-tool", "timeout": 3600,
                 "model": "gpt-luna", "session_id": "lead-session"}
        hook = role | {"action": "update", "event": event} | owner
        self.assertEqual(self.request(url, hook | {"terminal": "wrong"})[0], 409)
        self.assertEqual(self.request(url, hook | {"event": event | {"timeout": True}})[0], 400)
        self.assertEqual(self.request(url, hook | {"event": event | {"model": "../transcript.jsonl"}})[0], 400)
        status, lease = self.request(url, hook)
        self.assertEqual(status, 200)
        self.assertEqual(lease["harness"]["turn"]["tools"], {"remote-tool": lease["updated_at"] + 3600})
        self.assertEqual(lease["harness"]["model"], "gpt-luna")
        issue = self.request("/api/issues?repo=team/project&number=7")[1]["data"]
        self.assertEqual(issue["leases"][0]["session"], session)
        self.assertEqual({key: issue["leases"][0]["session"][key] for key in ("account", "host", "route")},
                         {"account": "sample-account", "host": "sample-host", "route": "sample-route"})
        self.assertEqual(self.request("/api/leases?repo=team/project")[1][0]["session"]["account"],
                         "sample-account")
        self.assertEqual(self.request(url, role | {"action": "delete"} | owner), (200, None))
        self.assertEqual(self.request(url, role | {"action": "delete"} | owner), (200, None))
        self.assertEqual(self.request(url), (200, []))

    def test_spawned_workers_are_recorded_only_for_the_current_coder_and_release_marks_them_done(self):
        url = "/api/leases?repo=team/project&number=7"
        coder = {key: f"coder-{key}" for key in ("dispatch", "terminal", "host", "account", "route", "tier")}
        owner = {key: coder[key] for key in ("dispatch", "terminal")}
        self.assertEqual(self.request(url, {"action": "open", "role": "coder", "stage": "Coding", "session": coder})[0],
                         200)
        closed = []
        for role, stage in (("reviewer", "Reviewing"), ("advisor", "Advising")):
            with self.subTest(role=role):
                session = coder | {"dispatch": f"{role}-dispatch", "terminal": f"{role}-terminal"}
                start = {"action": "open", "role": role, "stage": stage, "session": session}
                self.assertEqual(self.request(url, start | {"spawned_by": owner | {"terminal": "other"}})[0], 409)
                self.assertEqual(self.request(url, start | {"spawned_by": owner})[0], 200)
                spawned = {key: session[key] for key in ("dispatch", "terminal", "host")}
                row = next(row for row in self.request(url)[1] if row["role"] == "coder")
                self.assertEqual(row["spawned"], [*closed, spawned | {"done": False}])
                release = {"action": "delete", "role": role, "dispatch": session["dispatch"],
                           "terminal": session["terminal"]}
                self.assertEqual(self.request(url, release), (200, None))
                closed.append(spawned | {"done": True})
                self.assertEqual(self.request(url)[1][0]["spawned"], closed)

    def test_coder_escalation_replay_and_promotion_keep_restart_count_separate(self):
        url = "/api/leases?repo=team/project&number=7"
        owner = {"dispatch": "original", "terminal": "original-pane"}
        coder = owner | {"host": "fixture", "account": "original-account", "route": "codex/example/medium", "tier": "normal"}
        self.assertEqual(self.request(url, {"role": "coder", "action": "open", "stage": "Coding", "session": coder})[0], 200)
        ask = owner | {"role": "coder", "action": "escalate", "number": 1, "reason": "Repeated CI failure"}
        self.assertEqual(self.request(url, ask | {"terminal": "other"})[0], 409)
        self.assertEqual(self.request(url, ask | {"reason": "Line one\nLine two"})[0], 400)
        first = self.request(url, ask)[1]
        replay = self.request(url, ask)[1]
        self.assertEqual((replay["escalations"], replay["escalation_reason"], replay["restarts"]), (1, ask["reason"], 0))
        self.assertEqual(replay["escalated_at"], first["escalated_at"])
        successor = coder | {"dispatch": "successor", "terminal": "successor-pane", "tier": "hard"}
        move = ask | {"action": "promote", "number": 2, "session": successor}
        status, lease = self.request(url, move)
        self.assertEqual(status, 200)
        self.assertEqual((lease["session"], lease["escalations"], lease["restarts"]), (successor, 2, 0))
        self.assertEqual(lease["spawned"], [owner | {"host": coder["host"], "done": True}])
        self.assertEqual(self.request(url, move)[0], 409)

    def test_force_checks_are_coalesced_and_results_only_acknowledge_their_request(self):
        for kind in ("loop",):
            with self.subTest(kind=kind):
                force = f"/api/{kind}/check"
                result = f"/api/{kind}/result"
                status, first = self.request(force, {})
                self.assertEqual(status, 202)
                self.assertEqual(self.request(force, {}), (202, first))
                payload = {"checked_at": 100, "request_id": first["request_id"]}
                if kind == "loop":
                    payload |= {"actions": [{"action": "prompt", "issue": 7}], "hosts_down": [], "next_check_at": 160}
                self.assertEqual(self.request(result, payload)[0], 200)
                status, second = self.request(force, {})
                self.assertEqual(status, 202)
                self.assertGreater(second["request_id"], first["request_id"])
                self.assertEqual(self.request(result, payload)[1], second)
                self.assertEqual(self.request(f"/api/{kind}")[1]["pending"], True)
                self.assertEqual(self.request(f"/api/{kind}")[1]["result"], payload)

    def test_decisions_are_served_until_answered(self):
        from fleet.store import Decision, DecisionsStore
        store = DecisionsStore(self.tracking.accounts.path)
        self.assertEqual(self.request("/api/decisions"), (200, []))
        store.add(Decision("m1", "question", "ctx_1", "Subject", "Body", 100))
        self.assertEqual([row["message_id"] for row in self.request("/api/decisions")[1]], ["m1"])
        self.assertIn(("decisions", None), {key for key, _ in self.tracking.event_sources()})
        store.resolve("m1")
        self.assertEqual(self.request("/api/decisions"), (200, []))

    def test_decisions_include_the_latest_loop_backstop(self):
        from fleet.loop.run.backstop import publish_backstop
        flag = {"issue": 7, "tier": "hard", "condition": "after-advice", "reason": "stuck after advice: 2 rounds", "at": 100}
        publish_backstop(self.tracking.accounts, "team/project", [flag])
        status, items = self.request("/api/decisions")
        self.assertEqual(status, 200)
        self.assertEqual([(item["kind"], item["subject"]) for item in items], [("stuck", "#7 stuck after advice: 2 rounds")])
        publish_backstop(self.tracking.accounts, "team/project", [])
        self.assertEqual(self.request("/api/decisions"), (200, []))

    def test_a_newer_remote_card_value_can_win_at_the_first_post_write_poll(self):
        base = "?repo=team/project&number=7"
        self.request("/api/cards" + base, {"field": "stage", "value": "Coding"})
        self.poller.stage = "Done"
        self.poller.seen_revision = self.poller.requested_revision
        self.assertEqual(self.request("/api/issues" + base)[1]["data"]["card"]["stage"], {"name": "Done"})

    def test_project_sources_and_status_are_available_over_http(self):
        self.assertEqual(
            {project["repository"] for project in self.request("/api/projects")[1]},
            {"team/project", "team/other"},
        )
        for source in ("milestones", "pulls", "runs", "heads"):
            status, sample = self.request(f"/api/{source}?repo=team/project")
            self.assertEqual((status, sample["data"], sample["stale"]), (200, {}, False))
        status, state = self.request("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(state["next_poll_at"]["team/project"], 103)
        self.assertEqual(state["rest"]["available"], 10)
        self.assertEqual(state["sources"]["team/project"]["issues"]["age_seconds"], 0)

    def test_bad_write_and_foreign_origin_are_refused(self):
        self.assertEqual(self.request("/api/cards?repo=team/project&number=7",
                                      {"field": [], "value": None})[0], 400)
        self.assertEqual(self.request("/api/loop/result", {"checked_at": 1})[0], 400)
        malformed = Request(self.url + "/api/loop/check", data=b'{"x":0,"x":1}',
                            headers={"Content-Type": "application/json"})
        with self.assertRaises(HTTPError) as result:
            urlopen(malformed, timeout=2)
        self.assertEqual(result.exception.status, 400)
        result.exception.close()
        foreign = Request(self.url + "/api/loop/check", data=b"{}",
                          headers={"Content-Type": "application/json", "Origin": "https://example.test"})
        with self.assertRaises(HTTPError) as result:
            urlopen(foreign, timeout=2)
        self.assertEqual(result.exception.status, 403)
        result.exception.close()
        self.assertFalse(self.request("/api/loop")[1]["pending"])
