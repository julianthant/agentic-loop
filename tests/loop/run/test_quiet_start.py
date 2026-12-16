from pathlib import Path
from unittest.mock import patch

from fleet.loop.run import Project, actions
from fleet.loop.run.actions import Seat, claim_text
from fleet.orca import Orca
from fleet.store import LeaseSession, custody, open_project
from fleet.store.accounts import AccountKey, UsageReading
from tests.orca.support import Runner, ok, target
from tests.orca.test_worker_start import DISCOVERY_SCREEN, READY, STOPPED, unobserved_start
from tests.config import write_workflows

from .support import REPO, ROUTE, LoopCase, row
from .test_coder_split import BALANCED, CLAUDE
from .test_landing import LandingCase
from .test_review_rounds import ReviewCase


def grant(case, project, issue=2, *, quiet=True):
    mode = '"release"' if quiet == "release" else str(quiet).lower()
    example = Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml"
    write_workflows(project.root, "release.yml")
    (project.root / "fleet.toml").write_text(
        example.read_text() + '\n[hosts.mac]\ncheckout = "/checkouts/mac"\n'
        f'\n[custody.window]\nhost = "mac"\nquiet_start = {mode}\n')
    owner = {"dispatch": f"ctx_old_{issue}", "terminal": f"term_old_{issue}"}
    session = LeaseSession(**owner, host="mac", account="acct-mac", route=ROUTE, tier="normal")
    with open_project(project.database, clock=case.clock) as store:
        store.open_lease(issue, "coder", repository=project.repository, stage="Coding", session=session)
        custody.take(store, "window", issue, **owner)
    return owner


class QuietStartTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows.append(row(2, status="In Progress"))

    def assert_held(self):
        self.assertFalse(self.started())
        self.assertEqual([lease.issue for lease in self.leases()], [2])

    def test_grant_during_queued_coder_preparation_defers_launch(self):
        orca = self.orcas["mac"]
        ensure = orca.ensure_worktree
        owners = []

        def prepare(**fields):
            worktree = ensure(**fields)
            if not owners:
                owners.append(grant(self, self.project))
            return worktree

        with patch.object(orca, "ensure_worktree", side_effect=prepare):
            self.assertEqual(self.check()["actions"][0]["state"], "starting")
        [owner] = owners
        self.assertEqual(orca.workers, [])
        self.assert_held()

        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 2, **owner)
        self.assertTrue(self.started(issue=1))
        self.assertEqual(len(orca.workers), 1)
        self.assertEqual({lease.issue for lease in self.leases()}, {1, 2})

    def test_grant_after_discovery_stop_defers_the_replacement_command(self):
        account = ok({"codex": {"activeAccountId": "acct-mac"}})
        runner = Runner(account, unobserved_start(), DISCOVERY_SCREEN, target(), ok(STOPPED))
        owners = []

        def commands(argv, timeout):
            answer = runner(argv, timeout)
            if argv[1:3] == ["terminal", "close"]:
                owners.append(grant(self, self.project))
                runner.replies.extend([account, ok(READY | {"accountId": "acct-mac"}), ok({})])
            return answer

        def starts():
            return [argv[argv.index("--retry-request") + 1] for argv in runner.calls if argv[2] == "worker-start"]

        orca = Orca(commands)
        with (patch.object(Path, "home", return_value=self.dir),
              patch("fleet.orca.adapter.require_codex_wrapper"),
              patch.object(self.orcas["mac"], "start_worker", side_effect=orca.start_worker),
              patch("fleet.orca.failure.time.sleep")):
            self.check()
            [owner] = owners
            self.check()
            [first] = starts()
            self.assertEqual([lease.issue for lease in self.leases()], [2])
            with open_project(self.project.database, clock=self.clock) as store:
                custody.started(store, "window", 2, **owner)
            self.assertTrue(self.started(issue=1))
        _, second = starts()
        self.assertNotEqual(first, second)
        self.assertEqual({lease.issue for lease in self.leases()}, {1, 2})

    def test_measurement_start_ends_the_hold_and_retake_does_not(self):
        owner = grant(self, self.project)
        self.assert_held()
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertTrue(custody.take(store, "window", 2, **owner)["granted"])
        self.assert_held()
        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 2, **owner)
        self.assertTrue(self.started())

    def test_release_ends_the_hold(self):
        owner = grant(self, self.project)
        self.assert_held()
        with open_project(self.project.database, clock=self.clock) as store:
            custody.release(store, "window", 2, **owner)
        self.assertTrue(self.started())

    def test_hold_expires_at_twenty_minutes(self):
        owner = grant(self, self.project)
        self.clock.now += 1199
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(2, "coder", **owner)
        now = self.clock.now
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(now, ())}, now=now)
        self.assert_held()
        self.clock.now += 1
        self.assertTrue(self.started())
        with open_project(self.project.database) as store:
            self.assertEqual(custody.listing(store, "window")["holder"]["issue"], 2)

    def test_release_mode_holds_past_started_and_twenty_minutes_until_budget(self):
        owner = grant(self, self.project, quiet="release")
        with (self.project.root / "fleet.toml").open("a") as config:
            config.write("max_minutes = 25\n")
        self.assert_held()
        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 2, **owner)
            self.clock.now += 1499
            store.update_lease(2, "coder", **owner)
        now = self.clock.now
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(now, ())}, now=now)
        self.assert_held()
        self.clock.now += 1
        self.assertTrue(self.started())
        with open_project(self.project.database) as store:
            self.assertEqual(custody.listing(store, "window")["holder"]["issue"], 2)

    def test_an_ordinary_grant_allows_starts(self):
        grant(self, self.project, quiet=False)
        self.assertTrue(self.started())

    def promotion_mail(self, *, quiet):
        owner = grant(self, self.project, quiet=quiet)
        self.tracking.rows.append(row(3, status="In Progress"))
        self.open_lease(age=0, issue=3)
        with open_project(self.project.database, clock=self.clock) as store:
            custody.take(store, "window", 3, dispatch="ctx_old_3", terminal="term_old_3")
            custody.release(store, "window", 2, **owner)
        self.check()
        (body,) = [fields["body"] for name, fields in self.orcas["mac"].calls if name == "send_mail"]
        return body

    def test_promotion_mail_tells_the_quiet_holder_to_mark_measurement_start(self):
        body = self.promotion_mail(quiet=True)
        self.assertIn("fleet custody take window", body)
        self.assertIn("Run fleet custody started window when measurement begins.", body)
        self.assertIn("Run fleet custody release window when done.", body)

    def test_ordinary_promotion_mail_uses_the_existing_notice(self):
        self.assertEqual(
            self.promotion_mail(quiet=False),
            "You are next for window for 60 minutes. Run fleet custody take window and use the "
            "resource only when it reports granted. Run fleet custody release window when done.")

    def test_a_promoted_grant_gets_its_own_hold(self):
        owner = grant(self, self.project)
        self.tracking.rows.append(row(3, status="In Progress"))
        self.open_lease(age=0, issue=3)
        next_owner = {"dispatch": "ctx_old_3", "terminal": "term_old_3"}
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertFalse(custody.take(store, "window", 3, **next_owner)["granted"])
            custody.started(store, "window", 2, **owner)
            custody.release(store, "window", 2, **owner)
        self.assertFalse(self.started())
        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 3, **next_owner)
        self.assertTrue(self.started())


class OtherHostTest(LoopCase):
    hosts = ("mac", "pc")

    def test_another_projects_grant_excludes_only_its_host(self):
        root = self.dir / "other"
        root.mkdir()
        other = Project("example-org/other-app", root, root / "project.sqlite3", "main", self.project.hosts)
        self.loop.projects = (*self.loop.projects, other)
        self.loop.machine = BALANCED
        rows = self.tracking.rows
        claim = Seat("mac", "acct-mac", ROUTE, "normal", "0123456789ab")
        rows[0]["card"]["agent"] = {"text": claim_text(claim)}
        rows.append(row(3, body="Tier: normal\nKind: backend\nBranch: task/b"))
        self.tracking.issues = lambda repo: rows if repo == REPO else [row(2, status="In Progress")]
        now = self.clock.now
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(now, ()),
                                   AccountKey("pc", "claude", "acct-pc"): UsageReading(now, ())}, now=now)
        grant(self, other)
        self.assertTrue(self.started(issue=3))
        [lease] = self.leases()
        self.assertEqual((lease.issue, lease.session.host, lease.session.route), (3, "pc", CLAUDE))


class QuietConflictTest(LandingCase):
    def test_grant_during_conflict_preparation_releases_the_unused_seat_and_resumes(self):
        self.tracking.rows.append(row(2, status="In Progress"))
        orca = self.orcas["mac"]
        orca.worker_state.side_effect = lambda dispatch, **kwargs: (
            {"projection": {"liveness": {"verdict": "live"}}} if dispatch == "ctx_old_2"
            else self.worker_state(dispatch, **kwargs))
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs()
        worktree_head = actions.worktree_head
        owners = []

        def prepare(orca, path):
            owners.append(grant(self, self.project))
            return worktree_head(orca, path)

        with patch.object(actions, "worktree_head", side_effect=prepare):
            self.check()
        [owner] = owners
        self.assertEqual(orca.workers, [])
        self.check()
        self.assertEqual(orca.workers, [])
        pending = self.accounts.reservations(lambda connection: connection.execute(
            "SELECT request FROM seat_reservations WHERE settled_at IS NULL AND dispatch IS NULL").fetchall())
        self.assertEqual(pending, [])
        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 2, **owner)
        self.check()
        self.assertEqual(len(orca.workers), 1)
        self.assertIn("shared.txt", self.coders()[-1]["brief"])
        self.assertEqual({lease.issue for lease in self.leases()}, {1, 2})


class QuietReviewTest(ReviewCase):
    def test_release_mode_keeps_a_fresh_reviewer_waiting_after_started(self):
        self.tracking.rows.append(row(2, status="In Progress"))
        owner = grant(self, self.project, quiet="release")
        self.orcas["mac"].worker_state.side_effect = lambda dispatch, **kwargs: (
            {} if dispatch == owner["dispatch"] else self.worker_state(dispatch, **kwargs))
        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 2, **owner)
        self.green()
        self.assertEqual(self.reviewers(), [])
        with open_project(self.project.database, clock=self.clock) as store:
            custody.release(store, "window", 2, **owner)
        for _ in range(3):
            self.check()
        self.assertEqual(len(self.reviewers()), 1)

    def test_a_fresh_reviewer_waits_for_the_grant(self):
        self.tracking.rows.append(row(2, status="In Progress"))
        owner = grant(self, self.project)
        self.orcas["mac"].worker_state.side_effect = lambda dispatch, **kwargs: (
            {} if dispatch == owner["dispatch"] else self.worker_state(dispatch, **kwargs))
        self.green()
        self.assertEqual(self.reviewers(), [])
        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 2, **owner)
        for _ in range(3):
            self.check()
        self.assertEqual(len(self.reviewers()), 1)
