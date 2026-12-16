from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from fleet.tracking.poller import IssueFlights


class OverlappingReadsTest(TestCase):
    def test_completed_flight_is_not_shared_while_its_owner_returns(self):
        flights = IssueFlights(lambda: 100)
        key = ("repo", 9)
        observed = []

        class Completed(Future):
            def set_result(self, result):
                super().set_result(result)
                if result.data == "first":
                    observed.append(flights.read(key, lambda: "next", fresh=False)["data"])

        with patch("fleet.tracking.poller.Future", Completed):
            self.assertEqual(flights.read(key, lambda: "first", fresh=False)["data"], "first")
        self.assertEqual(observed, ["next"])

    def test_a_failed_forced_read_cannot_displace_an_inflight_success(self):
        for key, first_forced in [(("repo", 9), False), (("repo", 9, "comments"), True)]:
            with self.subTest(key=key):
                cache = IssueFlights(lambda: 100)
                first, second = Event(), Event()
                release = Event()

                def success():
                    first.set()
                    self.assertTrue(second.wait(4))
                    return "good"

                def failure():
                    second.set()
                    self.assertTrue(release.wait(4))
                    raise TimeoutError("failed refresh")

                with ThreadPoolExecutor(max_workers=3) as pool:
                    initial = pool.submit(cache.read, key, success, fresh=first_forced)
                    self.assertTrue(first.wait(4))
                    forced = pool.submit(cache.read, key, failure, fresh=True)
                    try:
                        warm = initial.result(timeout=4)
                        self.assertEqual(warm["data"], "good")
                        reader = pool.submit(cache.read, key, lambda: "next", fresh=False)
                        self.assertEqual(reader.result(timeout=2)["data"], "next")
                    finally:
                        release.set()
                    with self.assertRaisesRegex(TimeoutError, "failed refresh"):
                        forced.result(timeout=4)
                self.assertEqual(cache.read(key, lambda: "later", fresh=False)["data"], "later")

    def test_a_late_success_cannot_replace_a_newer_read_or_undo_invalidation(self):
        key = ("repo", 9)
        for invalidate in (False, True):
            with self.subTest(invalidate=invalidate):
                cache = IssueFlights(lambda: 100)
                started, release = Event(), Event()

                def slow():
                    started.set()
                    self.assertTrue(release.wait(4))
                    return "old"

                with ThreadPoolExecutor(max_workers=1) as pool:
                    old = pool.submit(cache.read, key, slow, fresh=False)
                    try:
                        self.assertTrue(started.wait(4))
                        if invalidate:
                            cache.invalidate(*key)
                            self.assertEqual(cache.read(key, lambda: "new", fresh=False)["data"], "new")
                        else:
                            cache.read(key, lambda: "new", fresh=True)
                    finally:
                        release.set()
                    self.assertEqual(old.result(timeout=4)["data"], "old")
                sample = cache.read(key, lambda: "reloaded", fresh=False)
                self.assertEqual(sample["data"], "reloaded")
