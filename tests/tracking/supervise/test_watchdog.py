from tempfile import TemporaryFile
from threading import Event, Thread
from time import sleep
from unittest import TestCase

from fleet.tracking.api import make_server
from fleet.tracking.supervise.code import CodeTracking
from fleet.tracking.supervise.watchdog import Watchdog, status_probe


class SlowTracking(CodeTracking):
    def __init__(self, delay):
        super().__init__({}, None, root=None, started=None)
        self.delay = delay
        self.released = Event()

    def status(self, **kwargs):
        self.released.wait(self.delay)
        return super().status(**kwargs)


class WatchdogTest(TestCase):
    def serve(self, tracking):
        server = make_server(("127.0.0.1", 0), tracking, token="secret")
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(tracking.released.set)
        return f"http://127.0.0.1:{server.server_port}/api/status"

    def watch(self, url, *, bound, run_for):
        log = TemporaryFile("w+")
        self.addCleanup(log.close)
        exits = []
        stop = Event()
        watchdog = Watchdog(status_probe(url, "secret", bound), interval=0.02, misses=2, log=log,
                            exit=lambda code: (exits.append(code), stop.set()), backstop=None)
        worker = Thread(target=watchdog.run, args=(stop,), daemon=True)
        worker.start()
        stop.wait(run_for)
        stop.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        log.seek(0)
        return exits, log.read()

    def test_a_hung_status_handler_dumps_stacks_and_exits(self):
        url = self.serve(SlowTracking(None))
        exits, log = self.watch(url, bound=0.2, run_for=10)
        self.assertEqual(exits, [1])
        self.assertIn("did not answer", log)
        self.assertIn("exiting for launchd to restart it", log)
        self.assertIn("Thread 0x", log)
        self.assertIn("in status", log)

    def test_slow_answers_under_the_bound_do_not_trigger_the_watchdog(self):
        url = self.serve(SlowTracking(0.1))
        exits, log = self.watch(url, bound=1, run_for=1.5)
        self.assertEqual(exits, [])
        self.assertEqual(log, "")

    def test_an_error_status_is_an_answer(self):
        tracking = SlowTracking(0)
        url = self.serve(tracking)
        self.assertTrue(status_probe(url, "wrong", 1)())
        self.assertTrue(status_probe(url, "secret", 1)())

    def test_a_refused_connection_is_a_miss(self):
        server = make_server(("127.0.0.1", 0), SlowTracking(0))
        port = server.server_port
        server.server_close()
        sleep(0.01)
        self.assertFalse(status_probe(f"http://127.0.0.1:{port}/api/status", None, 0.5)())
