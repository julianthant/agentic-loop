"""Refresh configured accounts and record quota failures."""

import re
from time import time

from fleet.accounts.usage.sources import OrcaUsage
from fleet.config.project import ConfigError
from fleet.orca.adapter import OrcaError
from fleet.store.accounts import AccountKey


def check_accounts(store, machine, *, read_host=None, now=None):
    """Take one snapshot and publish it through the accounts store."""
    now = time() if now is None else now
    configured = _configured_accounts(machine)
    if read_host is None:
        read_host = OrcaUsage(local_host=machine["accounts"].get("local_host", "local"))
    readings = {}
    for host in sorted({key.host for key in configured}):
        try:
            readings[host] = read_host(host)
        except (OSError, UnicodeError, OrcaError):
            readings[host] = {}
    store.record_pass({
        key: readings[key.host].get((key.agent, orca_id)) for key, orca_id in configured.items()
    }, now=now)


def check_if_due(store, machine, *, force=False, read_host=None, now=None):
    """Run one pass on request or when five minutes have elapsed. Return whether it ran."""
    now = time() if now is None else now
    last = store.last_checked_at()
    if not force and last is not None and now < last + 300:
        return False
    check_accounts(store, machine, read_host=read_host, now=now)
    return True


def hold_for_quota(store, key, *, resets_at, now=None):
    """Keep a known account out through a confirmed quota reset, in Unix seconds."""
    now = time() if now is None else now
    return now < resets_at and store.record_quota_hold(key, resets_at=resets_at)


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
            raise ConfigError("each account needs a list of host names or SSH aliases")
        for host in hosts:
            configured[AccountKey(host, agent, name)] = orca_id
    return configured


def _valid_host(host):
    return isinstance(host, str) and _HOST.fullmatch(host) is not None
