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
from fleet.loop.run.landing_switch import owners_lock
from fleet.store import open_project
from tests.cli.controls_support import REPO, ControlsCase
from tests.config import write_workflows

KEYS = 'landing_mode = "batch"\nlanding_batch_prefix = "landing/batch/"\nlanding_batch_workflow = "batch.yml"\n'


class LandingSwitchTest(ControlsCase):
    def setUp(self):
        super().setUp()
        with open_project(self.database) as store:
            store.set_operator_digest(sha256(b"private").hexdigest())
        self.enterContext(patch.dict("os.environ", {"FLEET_OPERATOR_TOKEN": "private"}))

    def pause(self):
        self.accounts.record_check("loop", {"checked_at": time(), "paused": True})
        self.own(self.database)

    def own(self, *databases):
        self.accounts.record_check("loop_projects", {
            "checked_at": time(), "projects": [[REPO, str(path.resolve())] for path in databases]})

    def mode(self):
        with open_project(self.database) as store:
            return store.landing_mode(REPO)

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
        write_workflows(self.root, "batch.yml")
        path = self.root / "fleet.toml"
        path.write_text(KEYS + path.read_text(encoding="utf-8"), encoding="utf-8")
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
        write_workflows(self.root, "batch.yml")
        path = self.root / "fleet.toml"
        path.write_text(KEYS + path.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(self.fleet("landing", "drain")[0], 0)
        other = self.root.parent / "other" / "project.sqlite3"
        for databases in ((self.database, other), (other,), ()):
            with self.subTest(databases=databases):
                self.own(*databases)
                code, _, error = self.fleet("landing", "switch", "batch")
                self.assertEqual((code, self.mode()["mode"]), (1, "serial"))
                self.assertIn("only project", error)
        self.own(self.database)
        self.assertEqual(self.fleet("landing", "switch", "batch")[0], 0)

    def test_a_switch_between_startup_validation_and_publication_stops_the_new_loop(self):
        self.pause()
        write_workflows(self.root, "batch.yml")
        path = self.root / "fleet.toml"
        other = self.root.parent / "other"
        copytree(self.root, other, ignore=ignore_patterns("roadmap"))
        self.assertEqual(self.fleet("landing", "drain")[0], 0)
        codes = []

        def bind(*_):
            path.write_text(KEYS + path.read_text(encoding="utf-8"), encoding="utf-8")
            codes.append(self.fleet("landing", "switch", "batch")[0])
            return "run_fleet"

        with (patch.dict("os.environ", {"ORCA_TERMINAL_HANDLE": "pane"}), patch("fleet.cli.loop.Orca"),
              patch("fleet.cli.loop.bind", side_effect=bind), patch("fleet.cli.loop.Loop") as loop,
              redirect_stderr(StringIO()) as error):
            self.assertEqual(main(["loop", str(self.root), str(other)]), 1)
        loop.assert_not_called()
        self.assertEqual((codes, self.mode()["mode"]), ([0], "batch"))
        self.assertIn("more than one project", error.getvalue())
        owned = self.accounts.check_state("loop_projects")["result"]["projects"]
        self.assertEqual(owned, [[REPO, str(self.database.resolve())]])

    def test_a_switch_waits_for_a_loop_that_is_publishing_its_projects(self):
        self.pause()
        write_workflows(self.root, "batch.yml")
        path = self.root / "fleet.toml"
        path.write_text(KEYS + path.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(self.fleet("landing", "drain")[0], 0)
        waiting = Thread(target=self.fleet, args=("landing", "switch", "batch"))
        with owners_lock():
            waiting.start()
            waiting.join(0.5)
            self.assertTrue(waiting.is_alive())
            self.own(self.database, self.root.parent / "other" / "project.sqlite3")
        waiting.join(10)
        self.assertEqual(self.mode()["mode"], "serial")

    def test_restart_refuses_two_serial_roots_once_either_saved_a_cutover(self):
        other = self.root.parent / "other"
        copytree(self.root, other, ignore=ignore_patterns("roadmap"))
        machine = {"accounts": {"local_host": "mac"}, "hosts": {}}
        roots = [self.root, other]
        self.assertEqual(len(projects_at(roots, machine)), 2)
        database = other.resolve() / "roadmap" / "project.sqlite3"
        with open_project(database) as store:
            store.change_landing_mode(store.landing_mode(REPO), REPO, mode="batch", phase="cutover", settings={},
                                      cutover={"head": "a" * 40, "heads": [[7, "a" * 40]], "generation": None})
        for order in (roots, roots[::-1]):
            with self.subTest(order=order), self.assertRaisesRegex(ConfigError, "more than one project"):
                projects_at(order, machine)
        self.assertEqual(len(projects_at([other], machine)), 1)

    def test_cutover_options_go_together(self):
        self.pause()
        self.assertEqual(self.fleet("landing", "drain")[0], 0)
        for options in (("--head", "a" * 40), ("--cutover", "7"), ("--with", "8")):
            with self.subTest(options=options):
                self.assertEqual(self.fleet("landing", "switch", "batch", *options)[0], 1)

    def test_status_still_works_inside_a_worker_session(self):
        with patch.dict("os.environ", {"FLEET_ROLE": "coder"}):
            self.assertEqual(main(["landing", "status", "--db", str(self.database)]), 0)
