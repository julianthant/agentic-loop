import re
from collections import defaultdict
from functools import partial
from time import time

from fleet.accounts.usage.sources import UNREACHABLE_ERROR, OrcaUsage, network_kind
from fleet.config.project import ConfigError
from fleet.orca.adapter import OrcaError
from fleet.store.accounts import UNREACHABLE, AccountKey, Unreachable

UNREACHABLE_BACKOFF = 60
UNREACHABLE_BACKOFF_MAX = 15 * 60
_SIGN_IN_REFUSAL = re.compile(
    r"\b(?:sign[ _-]?in required|log[ _-]?in required|please (?:sign|log) in|not logged in|"
    r"(?:please )?run /login|payment (?:is )?past due|payment required|billing (?:error|issue)|"
    r"credit balance is too low|authentication (?:failed|required))\b",
    re.IGNORECASE,
)
_PROVIDER_PREFIX = re.compile(r"(?:(?:API|fatal) )?error\b|account/read failed:|refresh failed:", re.IGNORECASE)
_PROVIDER_FAILURE = re.compile(r"\b(?:account/read failed|refresh failed|API error):[^\n]*", re.IGNORECASE)


def sign_in_refused(text, *, screen=False):
    return _refused(_SIGN_IN_REFUSAL, text, screen)


def provider_unreachable(text, *, screen=False):
    return _refused(UNREACHABLE_ERROR, text, screen)


def provider_outage(text, *, refused=False):
    named = next((kind for match in _PROVIDER_FAILURE.finditer(text) if (kind := network_kind(match.group()))), None)
    return named or (refused and network_kind(text)) or None


def unreachable_line(screen):
    return _refusal_line(UNREACHABLE_ERROR, screen)


def _refused(pattern, text, screen):
    return _refusal_line(pattern, text) is not None if screen else bool(pattern.search(text))


def _refusal_line(pattern, text):
    for line in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).lstrip(" │!✗❌■⚠").rstrip()
        if pattern.match(line) or (_PROVIDER_PREFIX.match(line) and pattern.search(line)):
            return line
    return None


def check_accounts(store, machine, *, read_host=None, now=None, clock=None):
    clock = clock or (time if now is None else lambda: now)
    now = clock() if now is None else now
    configured = _configured_accounts(machine)
    if read_host is None:
        read_host = OrcaUsage(machine)
    groups = defaultdict(list)
    for key in configured:
        groups[key.host, key.agent].append(key)
    found, backoffs = {}, []
    for host in sorted({key.host for key in configured}):
        kind = f"usage_unreachable:{host}"
        due = [agent for group_host, agent in sorted(groups) if group_host == host
               and not _waiting(store, f"{kind}:{agent}", now)]
        if not due or _waiting(store, kind, now):
            continue
        try:
            reading, failure = read_host(host), None
        except (OSError, UnicodeError, OrcaError) as error:
            reading, failure = None, Unreachable(clock(), _failure_kind(error))
        probed_at = failure.observed_at if failure else clock()
        backoffs.append((kind, partial(_settle_host, failure is not None, now, probed_at)))
        for agent in due:
            keys = groups[host, agent]
            if failure:
                found.update(dict.fromkeys(keys, failure))
                continue
            rows = {key: reading.get((agent, configured[key])) for key in keys}
            found.update(rows)
            backoffs.append((f"{kind}:{agent}", partial(_settle_group, rows, now, probed_at)))
    store.record_pass(found, now=now, roster=configured, backoffs=backoffs)


def _waiting(store, kind, now):
    held = store.check_state(kind)["result"] or {}
    return bool(held.get("failures")) and now < held["until"]


def _failure_kind(error):
    return network_kind(str(error)) or ("timeout" if isinstance(error, TimeoutError) else UNREACHABLE)


def _settle_group(rows, now, probed_at, held, observed):
    outage = all(isinstance(row, Unreachable) for row in rows.values())
    if outage and any(observed.get(key) is not None and row.observed_at <= observed[key] for key, row in rows.items()):
        return None
    return _settle_host(outage, now, probed_at, held, observed)


def _settle_host(failed, now, probed_at, held, observed):
    if held.get("checked_at") == now:
        return None
    if failed:
        failures = held.get("failures", 0) + 1
        until = probed_at + min(UNREACHABLE_BACKOFF * 2 ** (failures - 1), UNREACHABLE_BACKOFF_MAX)
        return {"failures": failures, "until": until, "checked_at": now, "probed_at": probed_at}
    return {"failures": 0, "until": probed_at, "checked_at": now} if held.get("failures") else None


def configured_usage(store, machine, *, now=None):
    roster = _configured_accounts(machine)
    return [row for row in store.list_accounts(now=now) if row.key in roster]


def hold_for_quota(store, key, *, resets_at, now=None):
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
