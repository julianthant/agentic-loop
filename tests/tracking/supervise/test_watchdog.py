import socket
from http.client import HTTPConnection
from tempfile import TemporaryFile
from threading import Event, Thread
from unittest import TestCase, mock

from fleet.tracking.api import make_server
from fleet.tracking.supervise.code import CodeTracking
from fleet.tracking.supervise.watchdog import Watchdog, status_probe


class SlowTracking(CodeTracking):
    def __init__(self, delay):
        super().__init__({}, None, root=None, started=None)
        self.delay = delay
        self.released = Event()
        self.entered = Event()

    def status(self, **kwargs):
        self.entered.set()
        self.released.wait(self.delay)
        return super().status(**kwargs)


class RawServer:
    def __init__(self, case, reply):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.reply, self.connections = reply, 0
        case.addCleanup(self.listener.close)
        Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            with client:
                client.settimeout(1)
                try:
                    client.recv(65536)
                    client.sendall(self.reply)
                except OSError:
                    pass


class WatchdogTest(TestCase):
    def serve(self, tracking, bind="127.0.0.1"):
        server = make_server((bind, 0), tracking, token="secret")
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(tracking.released.set)
        return server.server_port

    def watch(self, port, *, bound, run_for, bind="127.0.0.1"):
        log = TemporaryFile("w+")
        self.addCleanup(log.close)
        exits = []
        stop = Event()
        watchdog = Watchdog(status_probe("127.0.0.1", port, "secret", bound, server_name=bind), interval=0.02, misses=2, log=log,
                            exit=lambda code: (exits.append(code), stop.set()), backstop=None)
        worker = Thread(target=watchdog.run, args=(stop,), daemon=True)
        worker.start()
        stop.wait(run_for)
        stop.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        log.seek(0)
        return exits, log.read()

    def assert_dumped_and_exited(self, exits, log):
        self.assertEqual(exits, [1])
        self.assertIn("did not answer", log)
        self.assertIn("tracking is hung", log)
        self.assertRegex(log, r"(?m)^(Current thread|Thread) 0x")

    def test_a_hung_status_handler_dumps_stacks_and_exits(self):
        port = self.serve(SlowTracking(None))
        exits, log = self.watch(port, bound=0.2, run_for=10)
        self.assert_dumped_and_exited(exits, log)
        self.assertIn("in status", log)

    def test_slow_answers_under_the_bound_do_not_trigger_the_watchdog(self):
        port = self.serve(SlowTracking(0.1))
        exits, log = self.watch(port, bound=1, run_for=1.5)
        self.assertEqual(exits, [])
        self.assertEqual(log, "")

    def test_an_error_status_is_an_answer(self):
        port = self.serve(SlowTracking(0))
        self.assertTrue(status_probe("127.0.0.1", port, "wrong", 1)())
        self.assertTrue(status_probe("127.0.0.1", port, "secret", 1)())

    def test_a_refused_connection_is_a_miss(self):
        listener = socket.create_server(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.close()
        self.assertFalse(status_probe("127.0.0.1", port, None, 0.5)())

    def test_a_configured_proxy_neither_sees_the_token_nor_masks_a_hang(self):
        proxy = RawServer(self, b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        address = f"http://127.0.0.1:{proxy.port}"
        port = self.serve(SlowTracking(None))
        with mock.patch.dict("os.environ", {"HTTP_PROXY": address, "http_proxy": address, "ALL_PROXY": address,
                                            "NO_PROXY": "", "no_proxy": ""}):
            exits, log = self.watch(port, bound=0.2, run_for=10)
        self.assert_dumped_and_exited(exits, log)
        self.assertEqual(proxy.connections, 0)

    def test_a_truncated_answer_is_a_miss_and_the_watchdog_still_exits(self):
        truncated = RawServer(self, b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\nshort")
        self.assertFalse(status_probe("127.0.0.1", truncated.port, "secret", 1)())
        exits, log = self.watch(truncated.port, bound=1, run_for=10)
        self.assert_dumped_and_exited(exits, log)
        self.assertGreaterEqual(truncated.connections, 3)

    def test_a_probe_that_raises_counts_as_a_miss(self):
        log = TemporaryFile("w+")
        self.addCleanup(log.close)
        exits = []
        stop = Event()

        def probe():
            raise RuntimeError("unexpected")

        Watchdog(probe, interval=0.01, misses=2, log=log, exit=exits.append, backstop=None).run(stop)
        log.seek(0)
        self.assert_dumped_and_exited(exits, log.read())

    def test_a_wildcard_bind_reaches_the_hung_status_handler(self):
        tracking = SlowTracking(None)
        port = self.serve(tracking, bind="0.0.0.0")
        exits, log = self.watch(port, bound=0.2, run_for=10, bind="0.0.0.0")
        self.assertTrue(tracking.entered.is_set())
        self.assert_dumped_and_exited(exits, log)
        self.assertIn("in status", log)

    def test_a_wildcard_bind_still_refuses_a_loopback_host(self):
        port = self.serve(SlowTracking(None), bind="0.0.0.0")
        connection = HTTPConnection("127.0.0.1", port, timeout=2)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/status", headers={"Authorization": "Bearer secret"})
        with connection.getresponse() as response:
            self.assertEqual(response.status, 400)
