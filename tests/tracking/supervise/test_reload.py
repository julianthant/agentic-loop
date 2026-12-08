import json
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from urllib.error import URLError
from urllib.request import urlopen

from fleet.github.checkout import git
from fleet.tracking.api import make_server
from fleet.tracking.supervise import LOOP_DOWN_AFTER
from fleet.tracking.supervise.code import CodeTracking, checkout_head, record_loop_start

from .test_supervise import SupervisorCase


class ReloadCase(SupervisorCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.accounts.path).parent / "checkout"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fleet Tests")
        self.git("config", "user.email", "fleet@localhost")
        self.git("commit", "--allow-empty", "-m", "started")
        self.started = checkout_head(self.root)
        record_loop_start(self.accounts, self.root, self.started)
        self.orca.titles["term_orch"] = "orchestrator"
        tracking = CodeTracking({}, None, root=self.root, started=self.started, accounts_database=self.accounts.path)
        self.server = make_server(("127.0.0.1", 0), tracking)
        Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def git(self, *args):
        code, output = git(self.root, *args)
        self.assertEqual(code, 0, output)

    def advance(self):
        self.git("commit", "--allow-empty", "-m", "moved")
        return checkout_head(self.root)

    def wakes(self):
        return [fields["text"] for fields in self.calls("send_text") if fields["terminal"] == "term_orch"]

    def api_status(self):
        url = f"http://127.0.0.1:{self.server.server_port}/api/status"
        deadline = monotonic() + 5
        while True:
            try:
                with urlopen(url, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    return json.load(response)
            except (ConnectionError, TimeoutError, URLError):
                if monotonic() >= deadline:
                    raise
                Event().wait(0.01)

    def cross_outage(self):
        self.loop_checked(self.clock.now)
        self.tick(LOOP_DOWN_AFTER)
        self.assertEqual(self.calls("open_terminal"), [])
        self.tick(1)
        self.assertEqual(self.calls("open_terminal"), [
            {"worktree": "/checkouts/app", "title": "fleet loop", "command": "fleet loop /checkouts/app"}])
        self.tick(10)
        self.assertEqual(len(self.calls("open_terminal")), 1)

    def drop_replacement(self):
        handle = self.accounts.check_state("loop_tab")["result"]["terminal"]
        del self.orca.titles[handle]


class ReloadExitTest(ReloadCase):
    def test_one_tick_past_the_outage_opens_one_loop_and_a_dead_replacement_wakes_once(self):
        head = self.advance()
        self.cross_outage()
        self.assertEqual(self.wakes(), [])
        self.assertNotIn("loop_start", self.api_status())
        self.drop_replacement()
        self.tick()
        failure = {"target": head, "outcome": "failed", "error": "the replacement loop is not running"}
        self.assertEqual(self.wakes(), [f"Fleet loop failed to start on {head}: {failure['error']}"])
        self.assertEqual(self.api_status()["loop_start"], failure)
        self.assertEqual(self.api_status()["loop_start"], failure)
        self.assertNotEqual(self.api_status()["loop_start"]["outcome"], "started")
        self.tick()
        self.assertEqual(len(self.wakes()), 1)
        self.assertEqual(len(self.calls("open_terminal")), 1)
        self.assertEqual(self.api_status()["loop_start"], failure)

    def test_an_ordinary_outage_does_not_report_or_wake_a_failed_start(self):
        self.cross_outage()
        self.drop_replacement()
        self.tick()
        self.tick()
        self.assertEqual(self.wakes(), [])
        self.assertNotIn("loop_start", self.api_status())
        self.assertEqual(len(self.calls("open_terminal")), 1)

    def test_a_failed_open_on_new_code_wakes_once_and_stays_on_the_status(self):
        head = self.advance()
        self.loop_checked(self.clock.now)
        self.orca.fail_next("open_terminal")
        self.tick(LOOP_DOWN_AFTER + 1)
        failure = {"target": head, "outcome": "failed", "error": "open_terminal failed"}
        self.assertEqual(self.wakes(), [f"Fleet loop failed to start on {head}: {failure['error']}"])
        self.assertEqual(self.api_status()["loop_start"], failure)
        self.assertEqual(self.api_status()["loop_start"], failure)
        self.tick()
        self.assertEqual(len(self.wakes()), 1)
        self.assertEqual(self.api_status()["loop_start"], failure)
