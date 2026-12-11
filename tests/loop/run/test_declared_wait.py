from functools import partial
from unittest.mock import patch

from fleet.github.client import GitHub, GitHubError
from fleet.loop.decide import decide
from fleet.loop.run.inputs import read_ticket
from tests.github.fake import FakeGh

from .support import REPO, row
from .test_rounds import RoundCase


class DeclaredWaitTest(RoundCase):
    def setUp(self):
        self.graphql = GitHub.graphql
        super().setUp()

    def test_handoff_links_the_dependency_once_and_resumes_after_it_closes(self):
        waiting = self.tracking.rows[0]
        dependency = row(2, status="In Progress")
        self.tracking.rows.append(dependency)
        self.progress.write_text("Resume the unfinished change here.\n", encoding="utf-8")
        target = {"id": "I1", "state": "OPEN", "blockedBy": {"nodes": []}}
        gh = FakeGh(resumed=target)

        def github(args, payload):
            result = gh(args, payload)
            if gh.names()[-1] == "AddBlockedBy":
                target["blockedBy"]["nodes"].append({"id": "I2"})
                raise GitHubError("the blocked-by mutation applied but its reply was lost")
            return result

        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.assertEqual(self.leases(), [])
        self.assertIn(("close_terminal", {"terminal": "term_old_1"}), self.orcas["mac"].calls)
        client = GitHub(run=github)
        with (patch.object(client, "graphql", partial(self.graphql, client)),
              patch("fleet.loop.run.backstop.GitHub", return_value=client)):
            self.check()
            self.assertEqual(target["blockedBy"]["nodes"], [{"id": "I2"}])
            self.clock.now += 61
            self.check()
            self.assertEqual(gh.names().count("AddBlockedBy"), 1)
            self.assertEqual(waiting["card"]["stage"]["name"], "Waiting")
            self.assertEqual(waiting["card"]["step"]["text"], "Waiting for #2")
            waiting["blocked_by"].append({"number": 2, "state": "OPEN", "repository": {"nameWithOwner": REPO}})
            self.check()
            self.assertEqual(self.starts(), [])
            ticket, _ = read_ticket(waiting | {"card": waiting["card"] | {"status": {"name": "Todo"}}})
            self.assertEqual(decide([ticket], [], self.clock()), [])
            dependency["state"] = "closed"
            waiting["blocked_by"][0]["state"] = "CLOSED"
            for _ in range(3):
                self.check()

        [worker] = self.starts()
        self.assertIn(str(self.progress), worker["brief"])
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual(waiting["card"]["stage"]["name"], "Coding")
