import re
from time import time

from fleet.config.machine import orca_target
from fleet.orca.adapter import Orca, run_command
from fleet.store.accounts import Unreachable, UsageFailure, UsageReading, UsageWindow

UNREACHABLE_ERROR = re.compile(
    r"\b(?:timed out|timeout|unreachable|network error|fetch failed|connection (?:refused|reset)|stream disconnected|"
    r"error sending request|"
    r"could not resolve host|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENOTFOUND|EAI_AGAIN)\b",
    re.IGNORECASE,
)
SIGN_IN_REFUSAL = re.compile(
    r"\b(?:sign[ _-]?in required|log[ _-]?in required|please (?:sign|log) in|not (?:logged|signed) in|"
    r"(?:please )?run /login|payment (?:is )?past due|payment required|billing (?:error|issue)|"
    r"credit balance is too low|authentication (?:failed|required))\b",
    re.IGNORECASE,
)
_TIMEOUT = re.compile(r"\b(?:timed out|timeout|ETIMEDOUT)\b", re.IGNORECASE)


def network_kind(text):
    if not UNREACHABLE_ERROR.search(text):
        return None
    if re.search(r"\bdiscovery timed out\b", text, re.IGNORECASE):
        return "discovery timed out"
    return "timeout" if _TIMEOUT.search(text) else "unreachable"


class OrcaUsage:
    def __init__(self, machine, *, runner=run_command):
        self.machine = machine
        self.runner = runner

    def __call__(self, host):
        result = _object(
            Orca(runner=self.runner, timeout=20, **orca_target(self.machine, host)).call("account", "list")
        )
        limits = _object(result.get("rateLimits"))
        probed_at = time()
        candidates = {}
        for key, value in limits.items():
            if _accounts_list_agent(key) is not None:
                continue
            evidence = _evidence(value, probed_at)
            if evidence is None:
                continue
            account = _resolve_account(result, limits, key, value)
            if account:
                _keep(candidates, key, account, evidence)

        for key, value in limits.items():
            agent = _accounts_list_agent(key)
            if agent is None or not isinstance(value, list):
                continue
            for entry in value:
                account = _object(entry).get("accountId")
                evidence = _evidence(_object(entry).get("rateLimits"), probed_at)
                if isinstance(account, str) and account and evidence is not None:
                    _keep(candidates, agent, account, evidence)
        return {key: reading for key, (_, reading) in candidates.items()}


def _object(value):
    return value if isinstance(value, dict) else {}


def _nonempty(value):
    return value if isinstance(value, str) and value else None


def _number(value):
    return type(value) in (int, float) and 0 <= value < float("inf")


def _accounts_list_agent(key):
    if not isinstance(key, str) or not key.endswith("Accounts"):
        return None
    name = key.removesuffix("Accounts")
    if name.startswith("inactive") and len(name) > len("inactive"):
        name = name.removeprefix("inactive")
        name = name[0].lower() + name[1:]
    return name or None


def _keep(candidates, agent, account, evidence):
    existing = candidates.get((agent, account))
    if existing is None or evidence[0] > existing[0]:
        candidates[agent, account] = evidence


def _match_account(provider, *, subject=None, email=None):
    accounts = provider.get("accounts")
    if not isinstance(accounts, list):
        return None
    if _nonempty(subject):
        matches = [
            account_id for item in accounts
            if _object(item).get("subject") == subject
            and (account_id := _nonempty(_object(item).get("id")))
        ]
        if len(matches) == 1:
            return matches[0]
    if _nonempty(email):
        target = email.casefold()
        matches = [
            account_id for item in accounts
            if isinstance(_object(item).get("email"), str)
            and _object(item).get("email").casefold() == target
            and (account_id := _nonempty(_object(item).get("id")))
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _selected_from_list(entries):
    if not isinstance(entries, list):
        return None
    for flag in ("active", "selected"):
        matches = [
            account_id for entry in entries
            if _object(entry).get(flag) is True
            and (account_id := _nonempty(_object(entry).get("accountId")))
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _resolve_account(result, limits, agent, row):
    provider = _object(result.get(agent))
    meta = _object(_object(row).get("usageMetadata"))
    reading_account = _object(meta.get("readingAccount"))
    meta_account = _object(meta.get("account"))
    current = _object(provider.get("currentAccount"))
    current_match = (
        _match_account(provider, subject=current.get("subject"), email=current.get("email"))
        if current.get("identityKnown") is not False else None
    )
    return (
        _nonempty(reading_account.get("accountId"))
        or _nonempty(meta_account.get("id"))
        or _match_account(provider, email=meta_account.get("email"))
        or _nonempty(provider.get("activeAccountId"))
        or current_match
        or _nonempty(provider.get("selectedAccountId"))
        or _selected_from_list(limits.get(f"{agent}Accounts"))
        or "system"
    )


def _evidence(raw, probed_at):
    row = _object(raw)
    status = row.get("status")
    if not isinstance(status, str) or not status:
        return None
    idle = _idle_claude(row)
    reading = _reading(row, idle) if status == "ok" or idle else None
    if idle:
        return ((0, reading.observed_at, 1), reading) if reading else ((0, 0, 0), UsageFailure("stale-token", _observed(row) or probed_at))
    if reading is None:
        observed = _observed(row)
        error = row.get("error") if isinstance(row.get("error"), str) else ""
        kind = network_kind(error)
        failure = "sign-in" if SIGN_IN_REFUSAL.search(error) else _failure_kind(row)
        if kind or failure == "network":
            return (1, observed or float("inf"), 0), Unreachable(observed or probed_at, kind or "unreachable")
        return (1, observed or float("inf"), 0), UsageFailure(failure, observed or probed_at)
    return (1, reading.observed_at, 1), reading


def _observed(row):
    updated = row.get("updatedAt")
    return updated / 1000 if _number(updated) and updated else None


_FAILURE_KIND = re.compile(r"[a-z][a-z-]{0,31}")


def _failure_kind(row):
    kind = _object(row.get("usageMetadata")).get("failureKind")
    return kind if isinstance(kind, str) and _FAILURE_KIND.fullmatch(kind) else "error"


def _reading(row, idle):
    updated = row.get("updatedAt")
    if not _number(updated) or not updated:
        return None
    buckets = row.get("buckets")
    windows = _bucket_windows(buckets) if isinstance(buckets, list) and buckets else _top_windows(row)
    if windows:
        return UsageReading(updated / 1000, tuple(windows), idle=idle)
    return None


def _idle_claude(row):
    return (
        row.get("provider") == "claude" and row.get("status") == "error"
        and _object(row.get("usageMetadata")).get("failureKind") == "stale-token"
    )


def _top_windows(row):
    windows = []
    for name in ("session", "weekly"):
        raw_window = row.get(name)
        if raw_window is None:
            continue
        window = _object(raw_window)
        used = window.get("usedPercent")
        reset = window.get("resetsAt")
        if not _number(used) or (reset is not None and not _number(reset)):
            return None
        windows.append(UsageWindow(name, used, reset / 1000 if reset else None))
    return windows


def _bucket_name(bucket):
    name = bucket.get("name")
    group = bucket.get("group")
    if isinstance(name, str) and name.strip():
        name = name.strip()
        if isinstance(group, str) and group.strip() and group.strip().casefold() not in name.casefold():
            return f"{group.strip()} · {name}"
        return name
    if isinstance(group, str) and group.strip():
        window_name = bucket.get("windowName")
        if isinstance(window_name, str) and window_name.strip():
            return f"{group.strip()} · {window_name.strip()}"
        return group.strip()
    return None


def _bucket_windows(buckets):
    windows = []
    for raw_bucket in buckets:
        bucket = _object(raw_bucket)
        name = _bucket_name(bucket)
        used = bucket.get("usedPercent")
        reset = bucket.get("resetsAt")
        if not name or not _number(used) or (reset is not None and not _number(reset)):
            return None
        windows.append(UsageWindow(name, used, reset / 1000 if reset else None))
    return windows
