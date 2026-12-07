from math import inf
from time import monotonic

from .quota import PollUnavailable

CALL_SECONDS = 5


class DeadlineReached(PollUnavailable):
    def __init__(self, step):
        super().__init__(f"time budget reached before {step}")


class Deadline:
    def __init__(self, budget=None, reserve=0, clock=monotonic):
        self._clock = clock
        self._end = inf if budget is None else clock() + budget - reserve

    def left(self):
        return self._end - self._clock()

    @property
    def expired(self):
        return self.left() <= 0

    def timeout(self, step, seconds=CALL_SECONDS):
        left = self.left()
        if left <= 0:
            raise DeadlineReached(step)
        return min(seconds, left)


UNBOUNDED = Deadline()
