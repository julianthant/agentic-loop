import json
from contextlib import redirect_stderr
from hashlib import sha256
from io import StringIO
from shutil import copytree, ignore_patterns
from threading import Thread
from time import time
from unittest.mock import patch

from fleet.cli import main
from fleet.cli.loop import projects_at
from fleet.config import ConfigError
from fleet.loop.run.actions import Project
from fleet.loop.run.binding import coordinator
from fleet.loop.run.landing_switch import own_landings, owners_lock
from fleet.store import open_project
from tests.cli.controls_support import REPO, ControlsCase
from tests.config import write_workflows

KEYS = 'landing_mode = "batch"\nlanding_batch_prefix = "landing/batch/"\nlanding_batch_workflow = "batch.yml"\n'
SETTINGS = {"landing_mode": "batch", "landing_batch_prefix": "landing/batch/", "landing_batch_workflow": "batch.yml"}
CUTOVER = {"head": "a" * 40, "heads": [[7, "a" * 40]], "generation": None}


class LandingSwitchCase(ControlsCase):
    def setUp(self):
        super().setUp()
        with open_project(self.database) as store:
            store.set_operator_digest(sha256(b"private").hexdigest())
        self.enterContext(patch.dict("os.environ", {"FLEET_OPERATOR_TOKEN": "private"}))
        self.enterContext(patch("fleet.orca.custody.Path.home", return_value=self.root.parent))
        self.enterContext(patch("fleet.loop.run.landing_switch.OWNER_WAIT", 0))
        self.other = self.root.parent / "other"

    def pause(self):
        self.accounts.record_check("loop", {"checked_at": time(), "paused": True})

    def own(self, *databases, repo=REPO, validate=lambda: None):
        return own_landings([Project(repo, path.parent.parent, path, "main", {}) for path in databases], validate)

    def allow_batch(self):
        write_workflows(self.root, "batch.yml")
        path = self.root / "fleet.toml"
        path.write_text(KEYS + path.read_text(encoding="utf-8"), encoding="utf-8")

    def copy_checkout(self):
        copytree(self.root, self.other, ignore=ignore_patterns("roadmap"))
        return self.other.resolve() / "roadmap" / "project.sqlite3"

    def save(self, database, repo, **changes):
        with open_project(database) as store:
            store.change_landing_mode(store.landing_mode(repo), repo, idle=False, **changes)

    def drain(self):
        with self.own(self.database):
            self.assertEqual(self.fleet("landing", "drain")[0], 0)

    def loop(self, *roots, pane="pane", during=lambda _: None):
        error = StringIO()
        with (patch.dict("os.environ", {"ORCA_TERMINAL_HANDLE": pane}), patch("fleet.cli.loop.Orca"),
              patch("fleet.cli.loop.Loop") as loop, redirect_stderr(error)):
            loop.return_value.run.side_effect = during
            return main(["loop", "--paused", *map(str, roots)]), loop.called, error.getvalue()

    def mode(self):
        with open_project(self.database) as store:
            return store.landing_mode(REPO)


class LandingSwitchTest(LandingSwitchCase):
    def test_transition_needs_the_operator_and_a_paused_loop(self):
        code, _, error = self.fleet("landing", "drain")
        self.assertEqual(code, 1)
        self.assertIn("paused", error)
        self.pause()
        for env in ({"FLEET_OPERATOR_TOKEN": "wrong"}, {"FLEET_ROLE": "coder"}):
            with self.subTest(env=env), patch.dict("os.environ", env):
                self.assertEqual(self.fleet("landing", "drain")[0], 1)
        self.assertEqual(self.mode()["revision"], 0)

    def test_drain_switch_and_rollback_print_the_saved_record(self):
        self.pause()
        self.enterContext(self.own(self.database))
        self.allow_batch()
        self.assertEqual(json.loads(self.fleet("landing", "drain")[1])["phase"], "draining")
        code, out, error = self.fleet("landing", "switch", "batch")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual((json.loads(out)["mode"], self.mode()["phase"]), ("batch", "steady"))
        self.assertEqual(self.fleet("landing", "switch", "serial")[0], 1)
        self.assertEqual(self.fleet("landing", "drain")[0], 0)
        self.assertEqual(self.fleet("landing", "switch", "serial")[0], 0)
        self.assertEqual(self.mode()["mode"], "serial")

    def test_switch_refuses_a_second_serial_lander_for_the_same_repository(self):
        self.pause()
        self.allow_batch()
        self.drain()
        for databases in ((self.database, self.other / "project.sqlite3"), (self.other / "project.sqlite3",), ()):
            with self.subTest(databases=databases), self.own(*databases):
                code, _, error = self.fleet("landing", "switch", "batch")
                self.assertEqual((code, self.mode()["mode"]), (1, "serial"))
                self.assertIn("only project", error)
                self.assertEqual(self.fleet("landing", "drain")[0], 1)
        with self.own(self.database):
            self.assertEqual(self.fleet("landing", "switch", "batch")[0], 0)

    def test_a_live_loop_keeps_its_repository_until_it_exits(self):
        self.pause()
        database = self.copy_checkout()
        self.allow_batch()
        self.drain()
        seen = []

        def first(_):
            seen.append("first")
            code, started, error = self.loop(self.other, pane="pane-other")
            self.assertEqual((code, started), (1, False))
            self.assertIn("already lands", error)
            self.assertEqual(coordinator(self.accounts), "pane")
            with self.assertRaises(ConfigError):
                self.own(database, repo=REPO.upper())
            with self.own(database, repo="example-org/unrelated"):
                code, _, error = self.fleet("landing", "switch", "batch")
            self.assertEqual((code, error, self.mode()["mode"]), (0, "", "batch"))

        def second(_):
            seen.append("second")
            self.assertEqual(coordinator(self.accounts), "pane-other")
            self.assertEqual(self.loop(self.root)[:2], (1, False))
            before = self.mode()
            for command in (("drain",), ("switch", "serial"), ("switch", "batch")):
                code, _, error = self.fleet("landing", *command)
                self.assertEqual((code, self.mode()), (1, before))
                self.assertIn("only project", error)

        self.assertEqual(self.loop(self.root, during=first)[0], 0)
        self.assertEqual(self.loop(self.other, pane="pane-other", during=second)[0], 0)
        self.assertEqual(seen, ["first", "second"])

    def test_switch_refuses_another_checkout_that_shares_the_database(self):
        self.pause()
        self.allow_batch()
        self.copy_checkout()
        (self.other / "roadmap").symlink_to(self.database.parent, target_is_directory=True)
        seen = []

        def during(_):
            self.assertEqual(self.fleet("landing", "drain")[0], 0)
            error = StringIO()
            with redirect_stderr(error):
                code = main(["landing", "switch", "batch", "--project", str(self.other)])
            self.assertEqual((code, self.mode()["mode"]), (1, "serial"))
            self.assertIn("only project", error.getvalue())
            code, _, error = self.fleet("landing", "switch", "batch")
            self.assertEqual((code, error, self.mode()["mode"]), (0, "", "batch"))
            seen.append("owner")

        self.assertEqual(self.loop(self.root, during=during)[0], 0)
        self.assertEqual(seen, ["owner"])

    def test_a_respelled_repository_cannot_hide_the_owner_from_drain_rollback_or_restart(self):
        self.pause()
        self.copy_checkout()
        self.allow_batch()
        path = self.root / "fleet.toml"
        running, renamed = path.read_text(encoding="utf-8"), REPO.upper()
        respelled = running.replace(REPO, renamed)
        seen = []

        def refused(*commands):
            before = self.mode()
            path.write_text(respelled, encoding="utf-8")
            for command in commands:
                code, _, error = self.fleet("landing", *command)
                with open_project(self.database) as store:
                    self.assertEqual((code, store.landing_mode(renamed)["revision"]), (1, 0))
                self.assertIn("only project", error)
            path.write_text(running, encoding="utf-8")
            self.assertEqual(self.mode(), before)

        def during(_):
            refused(("drain",))
            self.assertEqual(self.fleet("landing", "drain")[0], 0)
            refused(("switch", "batch"), ("switch", "serial"))
            code, _, error = self.fleet("landing", "switch", "batch")
            self.assertEqual((code, error, self.mode()["mode"]), (0, "", "batch"))
            refused(("drain",), ("switch", "serial"))
            seen.append("owner")

        self.assertEqual(self.loop(self.root, during=during)[0], 0)
        self.save(self.database, renamed, phase="steady")
        view = json.loads(self.fleet("landing", "status")[1])["landing"]
        self.assertEqual((view["repository"], view["mode"]), (REPO, "batch"))
        path.write_text(respelled, encoding="utf-8")
        code, started, error = self.loop(self.root)
        self.assertEqual((code, started), (1, False))
        self.assertIn(f"saved for {REPO}", error)
        code, started, error = self.loop(self.other, self.root)
        self.assertEqual((code, started), (1, False))
        self.assertIn("more than one project", error)
        path.write_text(running, encoding="utf-8")

        def rollback(_):
            self.assertEqual(self.fleet("landing", "drain")[0], 0)
            self.assertEqual(self.fleet("landing", "switch", "serial")[0], 0)
            seen.append("rollback")

        self.assertEqual(self.loop(self.root, during=rollback)[0], 0)
        self.assertEqual((seen, self.mode()["mode"]), (["owner", "rollback"], "serial"))

    def test_a_replacement_loop_waits_for_the_old_one_without_blocking_commands(self):
        owner = self.own(self.database)

        def release(_):
            with owners_lock():
                owner.close()

        with (patch("fleet.loop.run.landing_switch.OWNER_WAIT", 30),
              patch("fleet.loop.run.landing_switch.sleep", side_effect=release) as sleep,
              self.own(self.other / "project.sqlite3")):
            sleep.assert_called_once()

    def test_a_switch_between_startup_validation_and_ownership_stops_the_new_loop(self):
        self.pause()
        self.copy_checkout()
        self.drain()
        codes = []

        def switch(**_):
            if not codes:
                self.allow_batch()
                with self.own(self.database):
                    codes.append(self.fleet("landing", "switch", "batch")[0])

        with (patch.dict("os.environ", {"ORCA_TERMINAL_HANDLE": "pane"}), patch("fleet.cli.loop.Orca", side_effect=switch),
              patch("fleet.cli.loop.bind") as bind, patch("fleet.cli.loop.Loop") as loop,
              redirect_stderr(StringIO()) as error):
            self.assertEqual(main(["loop", str(self.root), str(self.other)]), 1)
        loop.assert_not_called()
        bind.assert_not_called()
        self.assertEqual((codes, self.mode()["mode"]), ([0], "batch"))
        self.assertIn("more than one project", error.getvalue())
        with self.own(self.database):
            self.assertEqual(self.fleet("landing", "switch", "batch")[0], 0)

    def test_a_switch_waits_for_a_loop_that_is_claiming_its_projects(self):
        self.pause()
        self.allow_batch()
        self.drain()
        waiting = Thread(target=self.fleet, args=("landing", "switch", "batch"))

        def start():
            waiting.start()
            waiting.join(0.5)
            self.assertTrue(waiting.is_alive())

        with self.own(self.database, self.other / "project.sqlite3", validate=start):
            waiting.join(10)
            self.assertFalse(waiting.is_alive())
        self.assertEqual(self.mode()["mode"], "serial")

    def test_restart_refuses_two_serial_roots_once_either_saved_a_cutover(self):
        database = self.copy_checkout()
        other = self.other
        machine = {"accounts": {"local_host": "mac"}, "hosts": {}}
        roots = [self.root, other]
        self.assertEqual(len(projects_at(roots, machine)), 2)
        self.save(database, REPO, mode="batch", phase="cutover", base="main", settings=SETTINGS, cutover=CUTOVER)
        for order in (roots, roots[::-1]):
            with self.subTest(order=order), self.assertRaisesRegex(ConfigError, "more than one project"):
                projects_at(order, machine)
        self.assertEqual(len(projects_at([other], machine)), 1)

    def test_restart_finds_a_saved_cutover_beside_a_respelled_serial_record(self):
        database = self.copy_checkout()
        machine = {"accounts": {"local_host": "mac"}, "hosts": {}}
        for owner, stale in ((REPO, REPO.upper()), (REPO.upper(), REPO)):
            with self.subTest(owner=owner):
                projects_at([self.other], machine)
                self.save(database, owner, mode="batch", phase="cutover", base="main", settings=SETTINGS, cutover=CUTOVER)
                self.save(database, stale, mode="serial", phase="steady", cutover=None)
                for order in ((self.root, self.other), (self.other, self.root)):
                    with self.assertRaisesRegex(ConfigError, "more than one project"):
                        projects_at(order, machine)

    def test_cutover_options_go_together(self):
        self.pause()
        self.enterContext(self.own(self.database))
        self.assertEqual(self.fleet("landing", "drain")[0], 0)
        for options in (("--head", "a" * 40), ("--cutover", "7"), ("--with", "8")):
            with self.subTest(options=options):
                self.assertEqual(self.fleet("landing", "switch", "batch", *options)[0], 1)

    def test_status_still_works_inside_a_worker_session(self):
        with patch.dict("os.environ", {"FLEET_ROLE": "coder"}):
            self.assertEqual(main(["landing", "status", "--db", str(self.database)]), 0)
