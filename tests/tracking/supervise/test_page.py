import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, mock
from urllib.request import urlopen

from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.supervise.page import STAMP, existing_page, npm_build, prepare_page, web_tree
from tests.tracking.api.test_api import FakePoller
from tests.tracking.supervise.test_code import CodeCase


class PageBuildTest(CodeCase):
    def test_a_missing_or_changed_page_is_rebuilt_and_then_served(self):
        web = self.root / "web"
        web.mkdir()
        (web / "package.json").write_text("{}\n", encoding="utf-8")
        (web / "app.js").write_text("one\n", encoding="utf-8")
        self.git("add", "web")
        self.git("commit", "-m", "page")
        built = []

        def build(directory):
            built.append(Path(directory))
            dist = Path(directory) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text(f"built-{len(built)}", encoding="utf-8")

        self.assertIsNone(prepare_page(self.root.parent, build=build))
        self.assertEqual(built, [])
        dist = prepare_page(self.root, build=build)
        self.assertEqual(built, [web])
        self.assertEqual((dist / "index.html").read_text(encoding="utf-8"), "built-1")
        self.assertEqual((dist / STAMP).read_text(encoding="utf-8").strip(), web_tree(self.root))
        self.assertEqual(existing_page(self.root), dist)
        prepare_page(self.root, build=build)
        self.assertEqual(len(built), 1)
        (self.root / "NOTES").write_text("notes\n", encoding="utf-8")
        self.git("add", "NOTES")
        self.git("commit", "-m", "notes")
        prepare_page(self.root, build=build)
        self.assertEqual(len(built), 1)
        (web / "app.js").write_text("two\n", encoding="utf-8")
        self.git("add", "web/app.js")
        self.git("commit", "-m", "web again")
        prepare_page(self.root, build=build)
        self.assertEqual(len(built), 2)
        self.assertEqual((dist / "index.html").read_text(encoding="utf-8"), "built-2")
        url = self.serve(dist)
        with urlopen(url + "/", timeout=2) as page:
            self.assertEqual(page.read(), b"built-2")
        with urlopen(url + "/api/status", timeout=2) as status:
            self.assertEqual(status.headers["Content-Type"], "application/json")
            self.assertEqual(json.load(status)["next_poll_at"]["team/project"], 103)
        with urlopen(url + "/api/events", timeout=2) as stream:
            self.assertEqual(stream.headers["Content-Type"], "text/event-stream")
            self.assertEqual(stream.readline(), b"event: reset\n")
        shutil.rmtree(dist)
        prepare_page(self.root, build=build)
        self.assertEqual(len(built), 3)
        with urlopen(url + "/", timeout=2) as page:
            self.assertEqual(page.read(), b"built-3")

    def test_a_failed_build_leaves_no_stamp(self):
        web = self.root / "web"
        web.mkdir()
        (web / "package.json").write_text("{}\n", encoding="utf-8")
        self.git("add", "web")
        self.git("commit", "-m", "page")

        def build(_directory):
            raise ValueError("npm run build failed: missing vite")

        with self.assertRaises(ValueError):
            prepare_page(self.root, build=build)
        self.assertFalse((web / "dist" / STAMP).exists())

    def serve(self, dist):
        root = Path(self.enterContext(TemporaryDirectory()))
        tracking = Tracking({
            "team/project": Project(root / "project.sqlite3"),
        }, FakePoller(), accounts_database=root / "accounts.sqlite3")
        server = make_server(("127.0.0.1", 0), tracking, page=dist)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"


class NpmBuildTest(TestCase):
    def test_the_production_build_is_npm_run_build_in_web(self):
        web = Path("web")
        seen = []

        def run(argv, timeout, **options):
            seen.append((list(argv), timeout, options.get("cwd")))
            return 0, "", ""

        with mock.patch("fleet.tracking.supervise.page.run_orca", side_effect=run):
            npm_build(web)
        self.assertEqual(seen, [(["npm", "run", "build"], 600, web)])

    def test_a_failed_npm_build_names_the_failure(self):
        def run(_argv, _timeout, **_options):
            return 1, "", "missing vite"

        with mock.patch("fleet.tracking.supervise.page.run_orca", side_effect=run):
            with self.assertRaises(ValueError) as error:
                npm_build(Path("web"))
        self.assertIn("missing vite", str(error.exception))
        self.assertIn("npm run build", str(error.exception))
