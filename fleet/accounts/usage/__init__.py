"""Read Orca's account usage just in time and record quota failures."""

import re
from time import time

from fleet.accounts.usage.sources import OrcaUsage
from fleet.config.project import ConfigError
from fleet.orca.adapter import OrcaError
from fleet.store.accounts import AccountKey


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
    store.record_pass({
        key: readings[key.host].get((key.agent, orca_id)) for key, orca_id in configured.items()
    }, now=now)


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
