import unittest
from http.client import IncompleteRead
from threading import Event, Thread
from urllib.parse import urlencode

from fleet.tracking.poller import Poller, Response

PROJECT = {"repository": "sample/first", "board": 2}
SECOND = {"repository": "sample/second", "board": 4}


class Clock:
    now = 10000

    def __call__(self):
        return self.now


class FakeGitHub:
    def __init__(self):
        self.rest_calls = []
        self.graph_calls = []
        self.replies = {}

    def rest(self, path, etag):
        self.rest_calls.append((path, etag))
        if path in self.replies:
            return self.replies[path](etag)
        data = {"workflow_runs": []} if "/actions/runs?" in path else []
        if etag == '"empty"':
            return Response(304, {}, None)
        return Response(200, {"ETag": '"empty"'}, data)

    def graphql(self, query, variables):
        self.graph_calls.append((query, variables))
        return Response(200, {}, {"data": {
            "rateLimit": {"cost": 2},
            "nodes": [self.issue_details(id_) for id_ in variables["ids"]],
        }})

    def issue_details(self, id_):
        empty = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
        return {"id": id_, "parent": None, "subIssues": empty, "blockedBy": empty, "projectItems": empty}

    def serve(self, path, data, tag):
        self.replies[path] = lambda etag: Response(304, {}, None) if etag == tag else Response(
            200, {"ETag": tag}, data
        )


class PollerTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.github = FakeGitHub()
        self.poller = Poller([PROJECT], self.github, clock=self.clock)

    def test_not_modified_refreshes_sources_without_counted_calls(self):
        self.poller.poll()
        first_reads = len(self.github.rest_calls)
        self.assertGreaterEqual(first_reads, 5)
        self.assertEqual(self.poller.status()["rest"]["counted_last_hour"], first_reads)

        self.clock.now += 2
        self.poller.poll()
        self.assertEqual(len(self.github.rest_calls), first_reads)
        self.clock.now += 1
        self.poller.poll()
        self.assertEqual(len(self.github.rest_calls), 2 * first_reads)
        self.assertTrue(all(tag == '"empty"' for _, tag in self.github.rest_calls[first_reads:]))
        self.assertEqual(self.github.graph_calls, [])
        self.assertEqual(self.poller.status()["rest"]["counted_last_hour"], first_reads)
        self.assertEqual(self.poller.status()["rest"]["not_modified_last_hour"], first_reads)
        issues = self.poller.snapshot(PROJECT["repository"])["issues"]
        self.assertEqual(issues["data"], {})
        self.assertEqual(issues["last_good_at"], self.clock.now)
        self.assertFalse(issues["stale"])

    def test_one_changed_issue_causes_one_graphql_read(self):
        path = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        rows = [
            {"number": 1, "node_id": "issue-1", "state": "open", "body": "before"},
            {"number": 2, "node_id": "issue-2", "state": "open", "body": "steady"},
            {"number": 3, "node_id": "pull-3", "pull_request": {}},
        ]
        self.github.serve(path, rows, '"baseline"')
        self.poller.poll()
        self.assertEqual([variables["ids"] for _, variables in self.github.graph_calls], [["issue-1", "issue-2"]])
        self.github.graph_calls.clear()

        rows = [rows[1], rows[0] | {"body": "after"}, rows[2]]
        self.github.serve(path, rows, '"changed"')
        self.clock.now += 3
        self.poller.poll()

        self.assertEqual([variables["ids"] for _, variables in self.github.graph_calls], [["issue-1"]])
        snapshot = self.poller.snapshot(PROJECT["repository"])
        self.assertEqual(snapshot["issues"]["data"][1]["body"], "after")
        self.assertEqual(set(snapshot["issue_details"]["data"]), {1, 2})
        self.assertFalse(snapshot["issue_details"]["stale"])
        self.assertEqual(self.poller.status()["graphql"]["counted_last_hour"], 2)
        self.assertEqual(self.poller.status()["graphql"]["points_last_hour"], 4)

    def test_card_added_outside_fleet_to_an_unchanged_issue_appears_in_the_next_scan(self):
        path = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        self.github.serve(path, [{"number": 1, "node_id": "issue-1", "state": "open"}], '"steady"')
        card = {"id": "card", "isArchived": False, "project": {"number": 2, "owner": {"login": "sample"}}}
        items = []
        graphql = self.github.graphql

        def graph(query, variables):
            if "CardScan" not in query:
                reply = graphql(query, variables)
                nodes = reply.data["data"]["nodes"]
                nodes[0]["projectItems"]["nodes"] = [card] if items else []
                return reply
            return Response(200, {}, {"data": {"repositoryOwner": {"projectV2": {"items": {
                "nodes": items, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})

        self.github.graphql = graph
        repository = PROJECT["repository"]
        self.poller.poll()
        self.clock.now += 30
        self.poller.poll()
        self.assertEqual(self.poller.snapshot(repository)["issue_details"]["data"][1]["cards"], [])

        items.append({"updatedAt": "2026-12-05T10:00:00Z", "isArchived": False,
                      "content": {"number": 1, "repository": {"nameWithOwner": repository}}})
        self.clock.now += 30
        self.poller.poll()
        self.assertEqual(self.poller.snapshot(repository)["issue_details"]["data"][1]["cards"], [card])

    def test_one_projects_failure_only_ages_its_affected_source(self):
        poller = Poller([PROJECT, SECOND], self.github, clock=self.clock)
        poller.poll()
        first_at = self.clock.now
        path = "/repos/sample/first/branches?per_page=100&page=1"

        def offline(_):
            raise TimeoutError()

        self.github.replies[path] = offline
        self.clock.now += 29
        poller.poll()
        first = poller.snapshot(PROJECT["repository"])
        self.assertEqual(first["heads"]["last_good_at"], first_at)
        self.assertFalse(first["heads"]["stale"])

        self.clock.now += 1
        first = poller.snapshot(PROJECT["repository"])
        second = poller.snapshot(SECOND["repository"])
        self.assertTrue(first["heads"]["stale"])
        self.assertEqual(first["heads"]["age_seconds"], 30)
        self.assertEqual(first["heads"]["error"], "TimeoutError")
        self.assertFalse(first["pulls"]["stale"])
        self.assertTrue(all(not source["stale"] for source in second.values()))

    def test_below_github_floor_the_interval_widens_and_recovers(self):
        path = "/repos/sample/first/branches?per_page=100&page=1"
        start = self.clock.now
        self.github.replies[path] = lambda _: Response(200, {
            "etag": '"one"', "x-ratelimit-remaining": "3", "x-ratelimit-reset": str(start + 12),
        }, [])
        self.poller.poll()
        baseline = len(self.github.rest_calls)
        self.assertEqual(self.poller.status()["rest"]["remaining"], 3)
        self.assertEqual(self.poller.status()["next_poll_at"][PROJECT["repository"]], start + 12)
        self.clock.now += 11
        self.poller.poll()
        self.assertEqual(len(self.github.rest_calls), baseline)

        self.clock.now += 1
        self.github.serve(path, [], '"one"')
        self.poller.poll()
        self.assertGreater(len(self.github.rest_calls), baseline)
        self.assertEqual(self.poller.status()["next_poll_at"][PROJECT["repository"]], start + 15)

    def test_budget_caps_counted_calls_even_if_nothing_is_cacheable_for_an_hour(self):
        poller = Poller([PROJECT, SECOND], self.github, clock=self.clock,
                        hourly_limits={"rest": 40}, floor=10)
        start = self.clock.now

        def no_etags(path, _):
            self.github.rest_calls.append((path, None))
            return Response(200, {}, {"workflow_runs": []} if "/actions/runs?" in path else [])

        self.github.rest = no_etags
        for self.clock.now in range(start, start + 3600, 3):
            poller.poll()
        self.assertEqual(len(self.github.rest_calls), 40)
        self.assertEqual(poller.status()["rest"]["counted_last_hour"], 40)

        self.clock.now = max(start + 3600, poller.status()["next_poll_at"][PROJECT["repository"]])
        poller.poll()
        self.assertGreater(len(self.github.rest_calls), 40)
        self.assertLessEqual(poller.status()["rest"]["counted_last_hour"], 40)

    def test_open_issue_pages_are_conditionally_read_and_published_together(self):
        page = "/repos/sample/first/issues?per_page=100&page={}&state=open&sort=created&direction=asc"
        rows = [{"number": number, "node_id": f"issue-{number}"} for number in range(1, 102)]
        self.github.serve(page.format(1), rows[:100], '"page-one"')
        self.github.serve(page.format(2), rows[100:], '"page-two"')
        self.poller.poll()
        first = self.poller.snapshot(PROJECT["repository"])["issues"]
        self.assertEqual(set(first["data"]), set(range(1, 102)))

        self.github.serve(page.format(1), rows[:99] + [rows[99] | {"body": "changed"}], '"edited"')
        self.github.replies[page.format(2)] = lambda _: Response(503, {}, None)
        self.clock.now += 3
        self.poller.poll()
        failed = self.poller.snapshot(PROJECT["repository"])["issues"]
        self.assertEqual(failed["data"], first["data"])
        self.assertEqual(failed["last_good_at"], first["last_good_at"])

        self.github.serve(page.format(2), rows[100:], '"page-two"')
        self.clock.now += 3
        self.poller.poll()
        self.assertIn((page.format(2), '"page-two"'), self.github.rest_calls)
        recovered = self.poller.snapshot(PROJECT["repository"])["issues"]
        self.assertEqual(recovered["data"][100]["body"], "changed")
        self.assertEqual(recovered["last_good_at"], self.clock.now)

    def test_graphql_retries_incomplete_issue_after_a_304_without_refreshing_other_issues(self):
        path = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        self.github.serve(path, [{"number": 1, "node_id": "first"}, {"number": 2, "node_id": "second"}], '"rows"')
        good = self.github.issue_details("second")
        original = self.github.graphql

        def partially_available(query, variables):
            self.github.graph_calls.append((query, variables))
            return Response(200, {}, {
                "data": {"rateLimit": {"cost": 1}, "nodes": [None, good]},
                "errors": [{"path": ["nodes", 0], "message": "Issue details unavailable"}],
            })

        self.github.graphql = partially_available
        self.poller.poll()
        details = self.poller.snapshot(PROJECT["repository"])["issue_details"]
        self.assertTrue(details["stale"])
        self.assertEqual(set(details["data"]), {2})

        self.github.graphql = original
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual(self.github.graph_calls[-1][1], {"ids": ["first"]})
        details = self.poller.snapshot(PROJECT["repository"])["issue_details"]
        self.assertEqual(set(details["data"]), {1, 2})
        self.assertFalse(details["stale"])

    def test_retry_after_halts_requests_across_projects_until_it_expires(self):
        poller = Poller([PROJECT, SECOND], self.github, clock=self.clock)
        path = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        start = self.clock.now
        self.github.replies[path] = lambda _: Response(429, {"Retry-After": "24"}, {})
        poller.poll()
        self.assertEqual(len(self.github.rest_calls), 1)
        self.assertEqual(poller.status()["rest"]["retry_at"], start + 24)

        self.clock.now += 12
        poller.poll()
        self.assertEqual(len(self.github.rest_calls), 1)
        self.clock.now += 12
        self.github.serve(path, [], '"okay"')
        poller.poll()
        self.assertGreater(len(self.github.rest_calls), 1)
        self.assertEqual(poller.status()["next_poll_at"][SECOND["repository"]], start + 27)

    def test_milestones_carry_task_and_bug_totals_counted_only_when_the_milestone_changes(self):
        path = "/repos/sample/first/milestones?per_page=100&page=1&state=all"
        milestone = {"number": 3, "title": "Cut", "open_issues": 5, "closed_issues": 40}
        totals = {"open": 2, "closed": 38}  # Features and untyped issues make up the rest of the counters

        self.github.serve(path, [milestone], '"one"')
        for state in ("open", "closed"):
            query = f'repo:sample/first milestone:"Cut" type:Task,Bug is:issue state:{state}'
            self.github.replies["/search/issues?" + urlencode({"q": query, "per_page": 1})] = (
                lambda etag, state=state: Response(200, {}, {"total_count": totals[state]}))
        def searches():
            return [p for p, _ in self.github.rest_calls if p.startswith("/search/")]
        self.poller.poll()
        self.assertEqual(len(searches()), 2)
        self.assertEqual(self.poller.snapshot(PROJECT["repository"])["milestones"]["data"][3]["tickets"], totals)
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual(len(searches()), 2)
        self.github.serve(path, [milestone | {"closed_issues": 41}], '"two"')
        totals["closed"] = 39
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual(len(searches()), 4)
        self.assertEqual(self.poller.snapshot(PROJECT["repository"])["milestones"]["data"][3]["tickets"],
                         {"open": 2, "closed": 39})

    def test_run_publishes_other_projects_while_a_project_read_is_blocked(self):
        poller = Poller([PROJECT, SECOND], self.github, clock=self.clock)
        blocked, unblock, second_reads, stop = Event(), Event(), Event(), Event()
        first_path = "/repos/sample/first/branches?per_page=100&page=1"
        second_path = "/repos/sample/second/milestones?per_page=100&page=1&state=all"

        def blocked_read(_):
            blocked.set()
            unblock.wait(timeout=5)
            raise TimeoutError()

        def second_read(_):
            if blocked.wait(timeout=5):
                second_reads.set()
            return Response(200, {"etag": '"done"'}, [{"number": 12}])

        self.github.replies.update({first_path: blocked_read, second_path: second_read})
        runner = Thread(target=poller.run, args=(stop,), daemon=True)
        runner.start()
        try:
            self.assertTrue(second_reads.wait(timeout=5))
        finally:
            unblock.set()
            stop.set()
            runner.join(timeout=5)
        self.assertFalse(runner.is_alive())
        self.assertEqual(poller.snapshot(SECOND["repository"])["milestones"]["data"], {12: {"number": 12}})
        self.assertTrue(poller.snapshot(PROJECT["repository"])["heads"]["stale"])

    def test_issue_links_follow_cursors_and_cards_match_the_configured_board_owner(self):
        issue_path = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        self.github.serve(issue_path, [{"number": 7, "node_id": "issue"}], '"one"')
        card = {"id": "matching", "project": {"number": 2, "owner": {"login": "Sample"}}}
        wrong = {"id": "different-owner", "project": {"number": 2, "owner": {"login": "different"}}}
        left = {"number": 8, "state": "OPEN", "repository": {"nameWithOwner": "sample/first"}}
        right = {"number": 9, "state": "CLOSED", "repository": {"nameWithOwner": "sample/second"}}

        def graph(query, variables):
            self.github.graph_calls.append((query, variables))
            if "ids" in variables:
                node = self.github.issue_details("issue")
                node["blockedBy"] = {"nodes": [left], "pageInfo": {"hasNextPage": True, "endCursor": "more"}}
                node["projectItems"] = {"nodes": [wrong, card], "pageInfo": {"hasNextPage": False}}
                data = {"nodes": [node]}
            else:
                data = {"node": {"blockedBy": {"nodes": [right], "pageInfo": {"hasNextPage": False}}}}
            return Response(200, {}, {"data": data | {"rateLimit": {"cost": 1}}})

        self.github.graphql = graph
        self.poller.poll()
        details = self.poller.snapshot(PROJECT["repository"])["issue_details"]
        self.assertEqual(details["data"][7]["cards"], [card])
        self.assertEqual(details["data"][7]["blocked_by"], [left, right])
        self.assertEqual(self.github.graph_calls[1][1], {"id": "issue", "cursor": "more"})

    def test_run_retries_after_a_transport_exception(self):
        milestones_path = "/repos/sample/first/milestones?per_page=100&page=1&state=all"
        for failure in (IncompleteRead(b"partial"), RuntimeError("unexpected")):
            with self.subTest(failure=type(failure).__name__):
                clock, github = Clock(), FakeGitHub()
                poller = Poller([PROJECT], github, clock=clock)
                repository = PROJECT["repository"]

                def interrupted_read(_):
                    github.serve(milestones_path, [{"number": 5}], '"recovered"')
                    raise failure

                github.replies[milestones_path] = interrupted_read
                observations = []

                class TwoPasses:
                    def wait(self, seconds):
                        if len(observations) == 2:
                            return True
                        observations.append((seconds, poller.snapshot(repository)))
                        clock.now += seconds
                        return False

                poller.run(TwoPasses())

                self.assertEqual([wait for wait, _ in observations], [0, 3])
                failed = observations[1][1]
                self.assertEqual(failed["milestones"]["error"], type(failure).__name__)
                self.assertTrue(failed["milestones"]["stale"])
                self.assertEqual(failed["pulls"]["error"], None if isinstance(failure, IncompleteRead) else "RuntimeError")
                recovered = poller.snapshot(repository)["milestones"]
                self.assertEqual(recovered["data"], {5: {"number": 5}})
                self.assertIsNone(recovered["error"])
                self.assertFalse(recovered["stale"])

    def test_truncated_graphql_body_retries_without_discarding_the_rest_snapshot(self):
        issue_path = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        issue = {"number": 7, "node_id": "issue"}
        self.github.serve(issue_path, [issue], '"one"')
        normal_graphql = self.github.graphql

        def interrupted_read(query, variables):
            self.github.graphql = normal_graphql
            raise IncompleteRead(b"partial")

        self.github.graphql = interrupted_read
        repository = PROJECT["repository"]
        self.poller.poll()
        failed = self.poller.snapshot(repository)
        self.assertEqual(failed["issues"]["data"], {7: issue})
        self.assertTrue(failed["issue_details"]["stale"])

        self.clock.now += 3
        self.poller.poll()
        finished = self.poller.snapshot(repository)["issue_details"]
        self.assertEqual(set(finished["data"]), {7})
        self.assertFalse(finished["stale"])
