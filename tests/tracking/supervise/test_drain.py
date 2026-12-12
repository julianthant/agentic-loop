from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from fleet.tracking.api import make_server
from fleet.tracking.api.events import Events


class ServeDrainTest(TestCase):
    def test_shutdown_drains_a_held_lease_post(self):
        entered, release, closing, closed = Event(), Event(), Event(), Event()
        tracking = Mock(events=Events())
        tracking.event_sources.return_value = ()
        server = make_server(("127.0.0.1", 0), tracking)

        def write_lease(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test never released the lease write")
            return {"saved": True}

        def retire():
            server.shutdown()
            closing.set()
            server.server_close()
            closed.set()

        def post():
            request = Request(f"http://127.0.0.1:{server.server_port}/api/leases?repo=example/app&number=1",
                              data=b'{}', headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=5) as response:
                return response.read()

        with patch("fleet.tracking.api.http.write_lease", side_effect=write_lease), ThreadPoolExecutor(3) as pool:
            serving = pool.submit(server.serve_forever, 0.01)
            response = pool.submit(post)
            try:
                self.assertTrue(entered.wait(2))
                retirement = pool.submit(retire)
                self.assertTrue(closing.wait(2))
                self.assertFalse(closed.wait(0.2))
            finally:
                release.set()
                if not closing.is_set():
                    server.shutdown()
                    server.server_close()
            self.assertEqual(response.result(timeout=2), b'{"saved": true}')
            retirement.result(timeout=2)
            serving.result(timeout=2)
            self.assertTrue(closed.is_set())
