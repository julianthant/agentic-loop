from datetime import datetime, timezone
from unittest.mock import patch

from fleet.store import Decision, DecisionsStore, custody, open_project

from .support import LoopCase, row


class ParkedQuietTest(LoopCase):
    def test_rounds_stay_quiet_until_their_own_wait_changes(self):
        waits = ("issue:5", "custody", "operator", "ruling")
        self.tracking.rows = [row(number, status="In Progress") for number in range(1, 7)]
        for number, reason in enumerate(waits, 1):
            self.tracking.rows[number - 1]["card"]["step"] = {"text": f"Waiting on: {reason}"}
            self.open_lease(age=0, issue=number)
        self.open_lease(age=0, issue=6)
        decisions = DecisionsStore(self.accounts.path)
        decisions.add(Decision("q", "question", "ctx_old_3", "#3: Is proof ready?", "Is proof ready?",
                               self.clock.now, forward_id="forwarded"))
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_question("q", "ctx_old_3")
            for number in (6, 2):
                custody.take(store, "window", number, dispatch=f"ctx_old_{number}", terminal=f"term_old_{number}")
            for number in range(1, 5):
                store.update_lease(number, "coder", dispatch=f"ctx_old_{number}", terminal=f"term_old_{number}",
                                   event={"kind": "stop"})

        self.loop.progress_window = 30
        self.ruling("OWNER", self.clock.now - 60)
        self.check()
        self.clock.now += 31
        self.ruling("NONE", self.clock.now)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])

        dependency = self.tracking.rows[4]
        still_open = dict(dependency)
        dependency["state"] = "closed"
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            return still_open if number == 5 else fresh_issue(repo, number)

        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_mail", "term_old_1")])

        with open_project(self.project.database, clock=self.clock) as store:
            custody.release(store, "window", 6, dispatch="ctx_old_6", terminal="term_old_6")
        self.check_repeatedly()
        self.assertEqual(self.wakes()[1:], [("send_mail", "term_old_2")])

        self.assertTrue(decisions.record_answer("forwarded", "Yes, proceed."))
        self.check_repeatedly()
        replies = [fields for verb, fields in self.orcas["mac"].calls if verb == "reply"]
        self.assertEqual(len(replies), 1)
        self.assertIn("Yes, proceed.", replies[0]["body"])
        self.assertEqual(len(self.wakes()), 2)

        self.clock.now += 1
        self.ruling("MEMBER", self.clock.now)
        withdrawn = self.tracking.rows[3] | {"comments": []}
        with patch.object(self.tracking, "fresh_issue", side_effect=lambda repo, n: withdrawn if n == 4 else fresh_issue(repo, n)):
            self.check_repeatedly()
            self.assertEqual(len(self.wakes()), 2)
        self.check_repeatedly()
        self.assertEqual(self.wakes()[2:], [("send_mail", "term_old_4")])

    def check_repeatedly(self):
        for _ in range(4):
            self.check()

    def ruling(self, author, at):
        self.tracking.rows[3].setdefault("comments", []).append({
            "author_association": author, "body": "Ruling: proceed.",
            "created_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
        })

    def wakes(self):
        terminals = {f"term_old_{number}" for number in range(1, 5)}
        return [(verb, target) for verb, fields in self.orcas["mac"].calls
                if verb in ("send_text", "send_mail", "stop_worker")
                and (target := fields.get("to", fields.get("terminal"))) in terminals]
