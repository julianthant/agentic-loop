"""Read Orca's account usage just in time and record quota failures."""

import re
from collections import defaultdict
from time import time

from fleet.accounts.usage.sources import UNREACHABLE_ERROR, OrcaUsage
from fleet.config.project import ConfigError
from fleet.orca.adapter import OrcaError
from fleet.store.accounts import AccountKey, Unreachable

UNREACHABLE_BACKOFF = 60
UNREACHABLE_BACKOFF_MAX = 15 * 60
_SIGN_IN_REFUSAL = re.compile(
    r"\b(?:sign[ _-]?in required|log[ _-]?in required|please (?:sign|log) in|not logged in|"
    r"(?:please )?run /login|payment (?:is )?past due|payment required|billing (?:error|issue)|"
    r"credit balance is too low|authentication (?:failed|required))\b",
    re.IGNORECASE,
)


def sign_in_refused(text, *, screen=False):
    return _refused(_SIGN_IN_REFUSAL, text, screen)


def provider_unreachable(text, *, screen=False):
    return _refused(UNREACHABLE_ERROR, text, screen)


def _refused(pattern, text, screen):
    if not screen:
        return bool(pattern.search(text))
    for line in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).lstrip(" │!✗❌■⚠")
        if pattern.match(line) or (
            re.match(r"(?:(?:API|fatal) )?error\b", line, re.IGNORECASE) and pattern.search(line)
        ):
            return True
    return False


def check_accounts(store, machine, *, read_host=None, now=None):
    """Read Orca now on every configured host and record it as the reading the next pick uses."""
    now = time() if now is None else now
    configured = _configured_accounts(machine)
    if read_host is None:
        read_host = OrcaUsage(machine)
    groups = defaultdict(list)
    for key in configured:
        groups[key.host, key.agent].append(key)
    found = {}
    for host in sorted({key.host for key in configured}):
        kind = f"usage_unreachable:{host}"
        held, waiting = _backoff(store, kind, now)
        reading = None
        if not waiting:
            try:
                reading = read_host(host)
            except (OSError, UnicodeError, OrcaError):
                reading = None
            _settle(store, kind, held, reading is None, now)
        for (group_host, agent), keys in groups.items():
            if group_host == host:
                found.update(_agent_rows(store, f"{kind}:{agent}", reading, agent, keys, configured, now))
    store.record_pass(found, now=now)


def _agent_rows(store, kind, reading, agent, keys, configured, now):
    if reading is None:
        return {key: Unreachable(now) for key in keys}
    held, waiting = _backoff(store, kind, now)
    if waiting:
        return {key: Unreachable(now) for key in keys}
    rows = {key: reading.get((agent, configured[key])) for key in keys}
    _settle(store, kind, held, all(isinstance(row, Unreachable) for row in rows.values()), now)
    return rows


def _backoff(store, kind, now):
    held = store.check_state(kind)["result"] or {}
    return held, bool(held.get("failures")) and now < held["until"]


def _settle(store, kind, held, failed, now):
    if failed:
        failures = held.get("failures", 0) + 1
        until = now + min(UNREACHABLE_BACKOFF * 2 ** (failures - 1), UNREACHABLE_BACKOFF_MAX)
        store.record_check(kind, {"failures": failures, "until": until, "checked_at": now})
    elif held.get("failures"):
        store.record_check(kind, {"failures": 0, "until": now, "checked_at": now})


def configured_usage(store, machine, *, now=None):
    """Usage for this machine's configured accounts, even while the store awaits a fresh check."""
    roster = _configured_accounts(machine)
    return [row for row in store.list_accounts(now=now) if row.key in roster]


def hold_for_quota(store, key, *, resets_at, now=None):
    """Keep a known account out through a confirmed quota reset, in Unix seconds."""
    now = time() if now is None else now
    return now < resets_at and store.record_quota_hold(key, resets_at=resets_at, now=now)


_HOST = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")


def _configured_accounts(machine):
    accounts = machine["accounts"]
    if not _valid_host(accounts.get("local_host", "local")):
        raise ConfigError("accounts.local_host must name the local host")
    configured = {}
    for name, account in accounts.items():
        if name == "local_host":
            continue
        if not isinstance(account, dict):
            raise ConfigError("each account must be a table")
        agent = account.get("agent")
        hosts = account.get("hosts")
        orca_id = account.get("orca_id", name)
        if not isinstance(agent, str) or not agent or not isinstance(orca_id, str) or not orca_id:
            raise ConfigError("each account needs an agent and a nonempty Orca account ID")
        if not isinstance(hosts, list) or not hosts or not all(_valid_host(host) for host in hosts):
            raise ConfigError("each account needs a list of host keys")
        for host in hosts:
            configured[AccountKey(host, agent, name)] = orca_id
    return configured


def _valid_host(host):
    return isinstance(host, str) and _HOST.fullmatch(host) is not None
