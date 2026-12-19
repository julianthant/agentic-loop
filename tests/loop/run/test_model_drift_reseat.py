import time
from unittest.mock import patch

from fleet.loop.run import actions
from fleet.store import open_project, unserved
from fleet.store.accounts import AccountKey, UsageReading

from .support import REPO, ROUTE, LoopCase, row
from .test_harness import shown
from .test_review_rounds import OTHER, ReviewCase

MAC, SPARE = AccountKey("mac", "codex", "acct-mac"), AccountKey("mac", "codex", "acct-mac-2")


def seen(case, *keys):
    case.accounts.record_pass({key: UsageReading(case.clock.now - 30, ()) for key in keys}, now=time.time())


def report_model(case, role, model):
    [lease] = [lease for lease in case.leases() if lease.role == role]
    with open_project(case.project.database, clock=case.clock) as store:
        store.update_lease(1, role, dispatch=lease.session.dispatch, terminal=lease.session.terminal,
                           event={"kind": "prompt", "model": model, "session_id": "drift-session"})
    return lease


def hold(case, key, model):
    case.accounts.reservations(unserved.record, key, model, served="gpt-luna", repository=REPO, issue=9,
                               role="coder", at=case.clock.now)


def stopped(case):
    return [call["dispatch"] for name, call in case.orcas["mac"].calls if name == "stop_worker"]


class CoderDriftTest(LoopCase):
    def live_coder(self, model):
        self.tracking.rows = [row(1, status="In Progress")]
        seen(self, MAC, SPARE)
        self.open_lease(age=60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock)
        self.check()
        return report_model(self, "coder", model)

    def test_a_coder_on_a_model_its_account_does_not_serve_restarts_on_another_account(self):
        old = self.live_coder("gpt-luna")
        with patch.object(actions, "worktree_head", return_value="2" * 40):
            results = [self.check() for _ in range(2)]
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.session.route, lease.restarts), ("acct-mac-2", ROUTE, 1))
        self.assertIn(old.session.dispatch, stopped(self))
        self.assertEqual([flag for result in results for flag in result["decisions"]], [])
        [held] = results[-1]["unserved_models"]
        self.assertEqual((held["account"], held["model"], held["session_model"], held["issue"], held["role"]),
                         ("acct-mac", "gpt-sol", "gpt-luna", 1, "coder"))
        accounts = {row.key.account: row.unserved_models for row in self.accounts.list_accounts()}
        self.assertEqual(accounts, {"acct-mac": ("gpt-sol",), "acct-mac-2": ()})

    def test_a_drift_no_other_account_serves_is_listed_once_with_the_reason(self):
        hold(self, SPARE, "gpt-sol")
        old = self.live_coder("gpt-luna")
        results = [self.check() for _ in range(2)]
        [flag] = results[-1]["decisions"]
        self.assertEqual((flag["condition"], flag["issue"]), ("model_drift:coder", 1))
        self.assertIn("not re-seated: no other codex account serves gpt-sol", flag["reason"])
        self.assertEqual([lease.session.dispatch for lease in self.leases()], [old.session.dispatch])
        self.assertEqual(stopped(self), [])

    def test_a_session_that_runs_its_route_model_clears_the_hold_on_its_account(self):
        hold(self, MAC, "gpt-sol")
        old = self.live_coder("gpt-sol")
        result = self.check()
        self.assertEqual(result["unserved_models"], [])
        self.assertEqual([lease.session.dispatch for lease in self.leases()], [old.session.dispatch])
        self.assertEqual(stopped(self), [])


class ReviewerDriftTest(ReviewCase):
    def live_reviewer(self):
        seen(self, MAC, SPARE)
        self.green()
        old = self.reviewer()
        self.orcas["mac"].harness[old.session.dispatch] = shown(self.clock)
        self.check()
        return report_model(self, "reviewer", "gpt-luna")

    def test_a_reviewer_on_a_model_its_account_does_not_serve_is_replaced_on_the_same_head(self):
        old = self.live_reviewer()
        results = [self.check() for _ in range(3)]
        new = self.reviewer()
        self.assertNotEqual(new.session.dispatch, old.session.dispatch)
        self.assertEqual((new.commit, new.restarts, new.session.route), (old.commit, old.restarts + 1, OTHER))
        self.assertNotEqual(new.session.account, old.session.account)
        self.assertIn(old.session.dispatch, stopped(self))
        self.assertEqual(len(self.reviewers()), 2)
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual([flag for result in results for flag in result["decisions"]], [])

    def test_a_drifting_reviewer_at_the_reviewer_limit_is_listed_for_the_operator(self):
        old = self.live_reviewer()
        with open_project(self.project.database) as store:
            store._connection.execute("UPDATE leases SET restarts = 2 WHERE role = 'reviewer'")
            store._connection.commit()
        results = [self.check() for _ in range(2)]
        [flag] = results[-1]["decisions"]
        self.assertEqual(flag["condition"], "model_drift:reviewer")
        self.assertIn("not re-seated: 3 reviewers already ran on", flag["reason"])
        self.assertEqual(self.reviewer().session.dispatch, old.session.dispatch)
        self.assertEqual(stopped(self), [])
