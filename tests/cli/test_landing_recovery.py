import json

from fleet.cli.serve import projects_at as served_projects
from fleet.store import open_project
from tests.cli.controls_support import REPO
from tests.cli.test_landing_switch import SETTINGS, LandingSwitchCase
from tests.store.test_landing_batch import MEMBERS

BROKEN = {
    "partial": ('landing_batch_workflow = "batch.yml"\n', ""),
    "missing workflow": ('"batch.yml"', '"gone.yml"'),
}


class LandingRecoveryTest(LandingSwitchCase):
    def setUp(self):
        super().setUp()
        self.pause()
        self.allow_batch()
        self.path = self.root / "fleet.toml"
        self.good = self.path.read_text(encoding="utf-8")
        self.ran = []

    def edit(self, old, new):
        changed = self.good.replace(old, new)
        self.assertNotEqual(changed, self.good)
        self.path.write_text(changed, encoding="utf-8")

    def restore(self):
        self.path.write_text(self.good, encoding="utf-8")

    def command(self, *argv):
        code, out, error = self.fleet("landing", *argv)
        self.assertEqual((code, error), (0, ""))
        return json.loads(out)

    def refused(self, *argv):
        before = self.mode()
        code, _, error = self.fleet("landing", *argv)
        self.assertEqual((code, self.mode()), (1, before))
        return error

    def run_loop(self, during):
        def recorded(stop):
            during(stop)
            self.ran.append(during)

        code, _, error = self.loop(self.root, during=recorded)
        self.assertEqual((code, self.ran[-1:]), (0, [during]), error)

    def test_rollback_retires_a_respelled_drain_so_status_and_restart_keep_the_owner(self):
        for owner, alias in ((REPO, REPO.upper()), (REPO.upper(), REPO)):
            with self.subTest(owner=owner):
                self.restore()
                if owner != REPO:
                    self.edit(REPO, owner)

                def during(_, alias=alias):
                    self.command("drain")
                    self.command("switch", "batch")
                    self.save(self.database, alias, mode="serial", phase="draining")
                    self.command("drain")
                    self.command("switch", "serial")

                self.run_loop(during)
                view = self.command("status")["landing"]
                self.assertEqual((view["repository"], view["mode"], view["phase"]), (owner, "serial", "steady"))
                self.run_loop(lambda _: self.command("drain"))
                self.assertEqual(self.command("status")["landing"]["repository"], owner)
                with self.own(self.database, repo=owner):
                    self.command("switch", "serial")

    def test_a_drain_that_no_rollback_superseded_still_stops_the_loop(self):
        for other in (REPO.upper(), "example-org/renamed"):
            with self.subTest(other=other):
                self.save(self.database, other, phase="draining")
                code, started, error = self.loop(self.root)
                self.assertEqual((code, started), (1, False))
                self.assertIn(f"saved for {other}", error)
                self.save(self.database, REPO, phase="draining")
                code, started, error = self.loop(self.root)
                self.assertEqual((code, started), (1, False))
                self.assertIn("more than one saved landing mode", error)
                for repo in (other, REPO):
                    self.save(self.database, repo, phase="steady")

    def test_an_unrelated_drain_beside_a_batch_stops_startup_and_rollback(self):
        self.save(self.database, REPO, mode="batch", base="main", settings=SETTINGS)
        self.save(self.database, "example-org/renamed", phase="draining")
        code, started, error = self.loop(self.root)
        self.assertEqual((code, started), (1, False))
        self.assertIn("more than one saved landing mode", error)
        with self.own(self.database):
            for argv in (("drain",), ("switch", "serial")):
                self.assertIn("more than one saved landing mode", self.refused(*argv))
            self.save(self.database, "example-org/renamed", phase="steady")
            self.command("drain")
            self.command("switch", "serial")
        self.run_loop(lambda _: None)

    def test_an_active_batch_without_its_saved_settings_stops_startup_and_recovery(self):
        self.save(self.database, REPO, mode="batch", base="main", settings=SETTINGS)
        with open_project(self.database) as store:
            batch = store.start_batch(REPO, "a" * 40, MEMBERS, "cut", "batch.yml", mode=store.landing_mode(REPO))
            good = json.dumps(store.landing_mode(REPO))
        null = json.dumps(json.loads(good) | {"settings": None})
        for name, change, value, reason in (
                ("null settings", "UPDATE landing_modes SET record = ?", (null,), "corrupt"),
                ("missing row", "DELETE FROM landing_modes", (), "without its saved batch mode"),
                ("another owner", "INSERT INTO landing_modes VALUES ('example-org/renamed', ?)", (good,),
                 "without its saved batch mode")):
            with self.subTest(name=name):
                with open_project(self.database) as store, store._connection as db:
                    db.execute(change, value)
                code, started, error = self.loop(self.root)
                self.assertEqual((code, started), (1, False))
                self.assertIn(reason, error)
                with self.own(self.database):
                    for argv in (("drain",), ("drain", "--abandon", str(batch["generation"])), ("switch", "serial")):
                        code, _, error = self.fleet("landing", *argv)
                        self.assertEqual(code, 1)
                        self.assertIn(reason, error)
                with open_project(self.database) as store:
                    self.assertEqual(store.landing_batch(), batch)

    def test_a_changed_base_branch_is_refused_until_it_matches_the_running_loop(self):
        base = 'base_branch = "main"', 'base_branch = "trunk"'

        def during(_):
            self.edit(*base)
            self.assertIn("base branch", self.refused("drain"))
            self.restore()
            self.command("drain")
            self.edit(*base)
            for options in ((), ("--head", "a" * 40, "--cutover", "7")):
                self.assertIn("base branch", self.refused("switch", "batch", *options))
            self.restore()
            self.assertEqual(self.command("switch", "batch")["base"], "main")

        self.run_loop(during)
        self.edit(*base)
        code, started, error = self.loop(self.root)
        self.assertEqual((code, started), (1, False))
        self.assertIn("base branch main", error)
        self.restore()
        self.run_loop(lambda _: self.command("drain"))

    def test_an_active_batch_can_restart_drain_and_abandon_when_its_live_settings_break(self):
        for name, change in BROKEN.items():
            with self.subTest(name=name):
                self.restore()

                def activate(_):
                    self.command("drain")
                    self.command("switch", "batch")

                self.run_loop(activate)
                with open_project(self.database) as store:
                    batch = store.start_batch(REPO, "a" * 40, MEMBERS, name, "batch.yml", mode=store.landing_mode(REPO))
                self.assertIsNotNone(batch)
                self.edit(*change)
                self.assertEqual(list(served_projects([self.root])[0]), [REPO])

                def recover(_, batch=batch):
                    settings = self.mode()["settings"]
                    self.assertTrue(self.command("drain")["undrained"])
                    self.assertEqual(self.command("drain", "--abandon", str(batch["generation"]))["undrained"], [])
                    self.assertIn("fleet.toml must load", self.refused("switch", "batch"))
                    self.assertEqual(self.mode()["settings"], settings)
                    self.command("switch", "serial")

                self.run_loop(recover)
                code, started, error = self.loop(self.root)
                self.assertEqual((code, started), (1, False))
                self.assertIn("landing_", error)

    def test_broken_saved_settings_or_other_config_errors_still_stop_the_loop(self):
        self.save(self.database, REPO, mode="batch", base="main", settings={})
        self.assertEqual(self.loop(self.root)[:2], (1, False))
        self.save(self.database, REPO, settings=SETTINGS)
        self.run_loop(lambda _: None)
        self.edit("board = 1", 'board = "one"')
        code, started, error = self.loop(self.root)
        self.assertEqual((code, started), (1, False))
        self.assertIn("board", error)
        self.restore()
        with open_project(self.database) as store, store._connection as db:
            db.execute("UPDATE landing_modes SET record = '{}'")
        code, started, error = self.loop(self.root)
        self.assertEqual((code, started), (1, False))
        self.assertIn("corrupt", error)
