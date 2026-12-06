"""Read Orca's account usage just in time and record quota failures."""

import re
from time import time

from fleet.accounts.usage.sources import IdleReading, OrcaUsage
from fleet.config.project import ConfigError
from fleet.orca.adapter import OrcaError
from fleet.store.accounts import SIGN_IN_REQUIRED, AccountKey, UsageReading

_SIGN_IN_REFUSAL = re.compile(
    r"\b(?:sign[ _-]?in required|log[ _-]?in required|please (?:sign|log) in|not logged in|"
    r"(?:please )?run /login|payment (?:is )?past due|payment required|billing (?:error|issue)|"
    r"credit balance is too low|authentication (?:failed|required)|workspace routing discovery timed out)\b",
    re.IGNORECASE,
)


def sign_in_refused(text, *, screen=False):
    if not screen:
        return bool(_SIGN_IN_REFUSAL.search(text))
    for line in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).lstrip(" │!✗❌")
        if _SIGN_IN_REFUSAL.match(line) or (
            re.match(r"(?:(?:API|fatal) )?error\b", line, re.IGNORECASE) and _SIGN_IN_REFUSAL.search(line)
        ):
            return True
    return False


def check_accounts(store, machine, *, read_host=None, now=None):
    """Read Orca now on every configured host and record it as the reading the next pick uses."""
    now = time() if now is None else now
    configured = _configured_accounts(machine)
    if read_host is None:
        read_host = OrcaUsage(machine)
    readings = {}
    for host in sorted({key.host for key in configured}):
        try:
            readings[host] = read_host(host)
        except (OSError, UnicodeError, OrcaError):
            readings[host] = {}
    held = {
        row.key for row in store.list_accounts(now=now)
        if row.reason == SIGN_IN_REQUIRED or (row.quota_until is not None and now < row.quota_until)
    }
    store.record_pass({
        key: _confirmed(readings[key.host].get((key.agent, orca_id)), key in held, now)
        for key, orca_id in configured.items()
    }, now=now)


def _confirmed(reading, held, now):
    if not isinstance(reading, IdleReading):
        return reading
    return None if held else UsageReading(now, reading.windows)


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
