import json
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.tracking.api import Project, Tracking, make_server
from tests.tracking.api.test_api import FakePoller

INDEX = b"<head></head>page-marker"
TOKEN = "page<token>"


def page_token(body):
    line = next(part for part in body.splitlines() if part.startswith(b"  var token = "))
    return json.loads(line.removeprefix(b"  var token = ").removesuffix(b";"))


def boot(test, dist, token=None):
    root = Path(test.enterContext(TemporaryDirectory()))
    tracking = Tracking({
        "team/project": Project(root / "project.sqlite3"),
    }, FakePoller(), accounts_database=root / "accounts.sqlite3")
    server = make_server(("127.0.0.1", 0), tracking, token=token, page=dist)
    test.addCleanup(server.server_close)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    test.addCleanup(thread.join)
    test.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}", server.server_port


def read(url, path, headers=None):
    request = Request(url + path, headers=headers or {})
    try:
        response = urlopen(request, timeout=2)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers["Content-Type"], response.read()


class PageHTTPTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.dist = directory / "dist"
        assets = self.dist / "assets"
        assets.mkdir(parents=True)
        (self.dist / "index.html").write_bytes(INDEX)
        (assets / "app.js").write_bytes(b"asset-marker")
        nested = self.dist / "api"
        nested.mkdir()
        (nested / "events").write_bytes(b"static-events")
        (directory / "secret.txt").write_bytes(b"secret-marker")
        self.url, self.port = boot(self, self.dist, TOKEN)

    def browser(self):
        token = page_token(read(self.url, "/")[2])
        return {"Authorization": f"Bearer {token}", "Origin": f"http://127.0.0.1:{self.port}"}

    def test_the_page_and_its_assets_are_served_beside_the_api(self):
        first = read(self.url, "/")
        second = read(self.url, "/")
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1], "text/html; charset=utf-8")
        self.assertEqual(first[2], second[2])
        self.assertIn(b"page-marker", first[2])
        self.assertIn(b"window.fetch", first[2])
        self.assertIn(b"window.EventSource", first[2])
        self.assertEqual(page_token(first[2]), TOKEN)
        self.assertEqual(read(self.url, "/assets/app.js"),
                         (200, "text/javascript; charset=utf-8", b"asset-marker"))
        self.assertEqual(read(self.url, "/assets/app.js?v=1")[2], b"asset-marker")
        status, kind, body = read(self.url, "/api/status", self.browser())
        self.assertEqual(status, 200)
        self.assertEqual(kind, "application/json")
        self.assertEqual(json.loads(body)["next_poll_at"]["team/project"], 103)
        self.assertNotIn(b"page-marker", body)
        request = Request(self.url + "/api/events", headers=self.browser())
        with urlopen(request, timeout=2) as stream:
            self.assertEqual(stream.headers["Content-Type"], "text/event-stream")
            self.assertEqual(stream.readline(), b"event: reset\n")
            data = stream.readline()
            self.assertNotIn(b"static-events", data)
            self.assertNotIn(b"page-marker", data)

    def test_a_path_outside_the_build_is_not_served(self):
        for path in ("/../secret.txt", "/assets/../../secret.txt", "/%2e%2e/secret.txt",
                     "/index.html/../../secret.txt"):
            with self.subTest(path=path):
                connection = HTTPConnection("127.0.0.1", self.port, timeout=2)
                connection.request("GET", path)
                response = connection.getresponse()
                body = response.read()
                connection.close()
                self.assertNotEqual(response.status, 200)
                self.assertNotIn(b"secret-marker", body)

    def test_the_token_and_a_foreign_origin_still_guard_the_api(self):
        status, kind, body = read(self.url, "/api/status")
        self.assertEqual(status, 401)
        self.assertEqual(kind, "application/json")
        self.assertNotIn(b"page-marker", body)
        foreign = read(self.url, "/api/status", {
            "Authorization": f"Bearer {TOKEN}", "Origin": "https://example.test"})
        self.assertEqual(foreign[0], 403)
        self.assertEqual(read(self.url, "/")[0], 200)
        denied = read(self.url, "/api/events")
        self.assertEqual(denied[0], 401)
        self.assertEqual(denied[1], "application/json")
        self.assertNotIn(b"static-events", denied[2])


class OpenPageTest(TestCase):
    def test_an_open_service_returns_the_built_index_bytes(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        dist = directory / "dist"
        dist.mkdir()
        (dist / "index.html").write_bytes(INDEX)
        url, _port = boot(self, dist)
        status, kind, body = read(url, "/")
        self.assertEqual((status, kind, body), (200, "text/html; charset=utf-8", INDEX))
        self.assertEqual(read(url, "/")[2], body)
        self.assertNotIn(b"window.fetch", body)
        status, kind, payload = read(url, "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(kind, "application/json")
        self.assertEqual(json.loads(payload)["rest"]["available"], 10)
