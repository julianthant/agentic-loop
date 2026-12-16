from hashlib import sha256
import json
from time import time
from unittest.mock import patch

from fleet.cli import main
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

    def test_cutover_options_go_together(self):
        self.pause()
        self.assertEqual(self.fleet("landing", "drain")[0], 0)
        for options in (("--head", "a" * 40), ("--cutover", "7"), ("--with", "8")):
            with self.subTest(options=options):
                self.assertEqual(self.fleet("landing", "switch", "batch", *options)[0], 1)

    def test_status_still_works_inside_a_worker_session(self):
        with patch.dict("os.environ", {"FLEET_ROLE": "coder"}):
            self.assertEqual(main(["landing", "status", "--db", str(self.database)]), 0)
