"""Shared hourly budgets for all configured projects."""

import errno
import socket
from collections import Counter, deque
from contextvars import ContextVar
from threading import Lock
from urllib.error import HTTPError, URLError

CARD_ORIGIN = ContextVar("card_origin", default=("card", "card_write"))
ATTEMPT = ContextVar("attempt", default=None)
DEFAULT_LIMITS = {"rest": 4000, "graphql": 4000}
RESERVES = {"rest": 1, "graphql": 10}
UNCONNECTED = {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.EHOSTDOWN, errno.EADDRNOTAVAIL}


class PollUnavailable(RuntimeError):
    pass


class BudgetReached(PollUnavailable):
    def __init__(self, name, retry_at):
        self.name = name
        self.retry_at = retry_at
        super().__init__(f"GitHub {name} polling budget reached, retry_at={retry_at}")

    def fields(self):
        return {"error": str(self), "budget": self.name, "retry_at": self.retry_at}


def _header_int(headers, name):
    try:
        return int(headers[name])
    except (KeyError, TypeError, ValueError):
        return None


class Attempt:
    def __init__(self):
        self.connected = False
        self.failure = None

    def failed(self, error):
        if not self.connected and self.failure is None:
            self.failure = error


def never_sent(error, failure):
    if isinstance(error, URLError) and not isinstance(error, HTTPError):
        error = error.reason
    if failure is None or error is not failure:
        return False
    if isinstance(error, (ConnectionRefusedError, socket.gaierror)):
        return True
    return isinstance(error, OSError) and error.errno in UNCONNECTED


class Quota:
    def __init__(self, clock, hourly_limits, floor):
        self._clock = clock
        self._limits = DEFAULT_LIMITS | (hourly_limits or {})
        self._floor = floor
        self._calls = {name: deque() for name in RESERVES}
        self._counts = {name: Counter() for name in RESERVES}
        self._sources = {name: Counter() for name in RESERVES}
        self._issue_reads = Counter()
        self._unsent = {name: deque() for name in RESERVES}
        self._in_flight = dict.fromkeys(RESERVES, 0)
        self._remote = {name: (None, None) for name in RESERVES}
        self._retry_at = 0
        self._lock = Lock()

    def _forget(self, issue):
        if issue is not None:
            self._issue_reads[issue] -= 1
            if not self._issue_reads[issue]:
                del self._issue_reads[issue]

    def _budget(self, name, now, *, card=False):
        calls, counts, sources = self._calls[name], self._counts[name], self._sources[name]
        unsent = self._unsent[name]
        while unsent and unsent[0][0] <= now - 3600:
            self._forget(unsent.popleft()[1])
        while calls and calls[0][0] <= now - 3600:
            _, cost, source, issue, _ = calls.popleft()
            self._forget(issue)
            counts[cost] -= 1
            if not counts[cost]:
                del counts[cost]
            if cost:
                sources[source] -= cost
                if not sources[source]:
                    del sources[source]
        not_modified = counts[0]
        points = sum(cost * count for cost, count in counts.items())
        remaining, reset_at = self._remote[name]
        if reset_at is not None and reset_at <= now:
            remaining = reset_at = None
        available = self._limits[name] - points
        reserve = RESERVES[name] + (self._floor if card else 0)
        retry_at = self._retry_at if self._retry_at > now else 0
        if available < reserve:
            needed = reserve - available
            for at, cost, _, _, _ in calls:
                needed -= cost
                if needed <= 0:
                    retry_at = max(retry_at, at + 3600)
                    break
        if remaining is not None:
            available = min(remaining, available)
            if remaining < reserve:
                retry_at = max(retry_at, reset_at)
        if available - self._in_flight[name] < reserve and not retry_at:
            retry_at = now + 1
        return {
            "counted_last_hour": len(calls) - not_modified,
            "not_modified_last_hour": not_modified,
            "points_last_hour": points,
            "hourly_limit": self._limits[name],
            "floor": self._floor,
            "remaining": remaining,
            "reset_at": reset_at,
            "retry_at": retry_at or None,
            "available": max(0, available - self._in_flight[name]),
        }

    def status(self):
        with self._lock:
            now = self._clock()
            budgets = {name: self._budget(name, now) | {"points_last_hour_by_source": dict(self._sources[name])}
                       for name in RESERVES}
            callers, issues = Counter(), Counter()
            for (caller, issue), count in self._issue_reads.items():
                callers[caller] += count
                issues[issue] += count
            budgets["rest"]["issue_reads_last_hour"] = {"by_caller": dict(callers), "by_issue": dict(issues)}
            demand = {}
            for _, cost, source, _, origin in self._calls["graphql"]:
                if origin:
                    caller, reason = origin
                    reasons = demand.setdefault(source, {}).setdefault(caller, {})
                    reasons[reason] = reasons.get(reason, 0) + cost
            budgets["graphql"]["demand_points_last_hour"] = demand
            return budgets

    def request(self, name, source, read, *, issue=None):
        origin = None
        if isinstance(source, tuple):
            source, caller, reason = source
            origin = caller, reason
        card = source == "card_field" or origin is not None and origin[0] == "card"
        if card:
            origin = CARD_ORIGIN.get()
        reserve = RESERVES[name]
        with self._lock:
            now = self._clock()
            budget = self._budget(name, now, card=card)
            if budget["retry_at"] is not None or budget["available"] < reserve:
                raise BudgetReached(name, budget["retry_at"])
            self._in_flight[name] += reserve
        attempt = Attempt()
        token = ATTEMPT.set(attempt)
        try:
            result = read()
        except BaseException as error:
            self._charge(name, reserve, source, issue, origin, None, sent=not never_sent(error, attempt.failure))
            raise
        finally:
            ATTEMPT.reset(token)
        self._charge(name, reserve, source, issue, origin, result)
        return result

    def _charge(self, name, reserve, source, issue, origin, result, *, sent=True):
        with self._lock:
            self._in_flight[name] -= reserve
            now = self._clock()
            if not sent:
                if issue is not None:
                    self._unsent[name].append((now, issue))
                    self._issue_reads[issue] += 1
                return
            cost = self._record(name, result, now) if result is not None else reserve
            self._calls[name].append((now, cost, source, issue, origin))
            if issue is not None:
                self._issue_reads[issue] += 1
            self._counts[name][cost] += 1
            if cost:
                self._sources[name][source] += cost

    def _record(self, name, result, now):
        headers = result.headers
        remaining = _header_int(headers, "x-ratelimit-remaining")
        reset_at = _header_int(headers, "x-ratelimit-reset")
        if remaining is not None and reset_at is not None:
            old_remaining, old_reset_at = self._remote[name]
            if old_reset_at == reset_at:
                remaining = min(old_remaining, remaining)
            if old_reset_at is None or reset_at >= old_reset_at:
                self._remote[name] = remaining, reset_at

        body = result.data if isinstance(result.data, dict) else {}
        retry = _header_int(headers, "retry-after")
        error_text = str(body.get("errors", "")) + str(body.get("message", ""))
        secondary = "secondary rate limit" in error_text.lower()
        if retry is not None or secondary or (result.status == 429 and remaining != 0):
            self._retry_at = max(self._retry_at, now + (retry if retry is not None and retry > 0 else 60))
        if name == "rest" and result.status == 304:
            return 0
        if name == "graphql" and result.status == 200:
            data = body.get("data")
            rate = data.get("rateLimit") if isinstance(data, dict) else None
            cost = rate.get("cost") if isinstance(rate, dict) else None
            if type(cost) is int and cost > 0:
                return cost
        return RESERVES[name]
