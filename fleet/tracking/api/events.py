import sys
from collections import deque
from threading import Condition, Event, Thread
import json

from fleet.config.project import ConfigError
from fleet.store import StoreError


class Events:
    def __init__(self):
        self._condition = Condition()
        self._frames = deque(maxlen=64)
        self._sequence = 0
        self._revision = 0

    def revision(self):
        with self._condition:
            return self._revision

    def publish(self, event, data, *, immediate=False, observed_at=None):
        frame = f"event: {event}\ndata: ".encode() + json.dumps(data, allow_nan=False).encode() + b"\n\n"
        with self._condition:
            if observed_at is not None and observed_at != self._revision:
                return False
            if immediate:
                self._revision += 1
            self._sequence += 1
            self._frames.append((self._sequence, frame))
            self._condition.notify_all()
            return True

    def stream(self, stop):
        with self._condition:
            cursor = self._sequence
        yield b"event: reset\ndata: {}\n\n"
        while not stop.is_set():
            with self._condition:
                self._condition.wait_for(lambda: stop.is_set() or self._sequence != cursor, timeout=5)
                if stop.is_set():
                    return
                if cursor == self._sequence:
                    frames = [b": keepalive\n\n"]
                elif self._frames[0][0] > cursor + 1:
                    frames = [b"event: reset\ndata: {}\n\n"]
                else:
                    frames = [frame for sequence, frame in self._frames if sequence > cursor]
                cursor = self._sequence
            yield from frames

    def wake(self):
        with self._condition:
            self._condition.notify_all()


class Observer:
    def __init__(self, tracking):
        self._tracking = tracking
        self._seen = {}
        self.stop = Event()
        self.thread = Thread(target=self._observe, daemon=True)

    def _observe(self):
        failure = None
        while not self.stop.is_set():
            try:
                self._cycle()
                failure = None
            except (StoreError, ConfigError) as error:
                if str(error) != failure:
                    print(f"fleet serve: the event observer skipped a cycle: {error}", file=sys.stderr)
                failure = str(error)
            self.stop.wait(0.5)

    def _cycle(self):
        try:
            self._tracking.publish_events()
        except StoreError:
            pass
        revision = self._tracking.events.revision()
        for (resource, repo), data in self._tracking.event_sources():
            if self.stop.is_set():
                return
            key = resource, repo
            if key in self._seen and self._seen[key] == data:
                continue
            if self._tracking.events.publish(resource, {"repository": repo, "data": data}, observed_at=revision):
                self._seen[key] = data
