import hashlib
import re
from collections import defaultdict
from dataclasses import replace
from functools import partial
from math import inf, nextafter
from time import time

from fleet.accounts.pick import account_limit
from fleet.accounts.usage.sources import SIGN_IN_REFUSAL, UNREACHABLE_ERROR, OrcaUsage, network_kind
from fleet.config.project import ConfigError
from fleet.orca.adapter import OrcaError
from fleet.orca.harness import quota_lines, read_harness
from fleet.store.accounts import UNREACHABLE, AccountKey, Unreachable

UNREACHABLE_BACKOFF = 60
UNREACHABLE_BACKOFF_MAX = 15 * 60
_PROVIDER_PREFIX = re.compile(r"(?:(?:API|fatal) )?error\b|account/read failed:|refresh failed:", re.IGNORECASE)
_PROVIDER_FAILURE = re.compile(r"(?:account/read failed|refresh failed|API error):[^\n]*", re.IGNORECASE)
_LAUNCH_FAILURE = re.compile(r"^(?:orchestration worker-start|agent launch) failed \(exit \d+\): ")
_REQUEST_CONFLICTS = {"request_mismatch", "retry_not_replayable", "agent_session_operation_conflict"}
_TRANSPORT_TIMEOUT = re.compile(r"\(exit 124\): invalid JSON")


def sign_in_refused(text, *, screen=False):
    return _refused(SIGN_IN_REFUSAL, text, screen)


def provider_unreachable(text, *, screen=False):
    return _refused(UNREACHABLE_ERROR, text, screen)


def launch_evidence(error):
    chain = []
    while isinstance(error, OrcaError) and error not in chain:
        chain.append(error)
        error = error.__cause__ or error.__context__
    for found in chain:
        if found.provider_diagnostic:
            return _target_evidence(found.provider_diagnostic, found)
    for found in chain:
        if not isinstance(found.__cause__, OrcaError) and (prefix := _LAUNCH_FAILURE.match(message := str(found))):
            if found.code in _REQUEST_CONFLICTS:
                return None
            code = (found.code or "").replace("_", " ")
            if code and SIGN_IN_REFUSAL.match(code):
                return "sign-in", found.observed_at
            return _target_evidence(message[prefix.end():].removeprefix(f"{found.code}: " if found.code else ""), found)
    return None


def launch_outage(error):
    evidence = launch_evidence(error)
    return evidence[0] if evidence and evidence[0] != "sign-in" else None


def _target_evidence(diagnostic, error):
    if SIGN_IN_REFUSAL.match(diagnostic):
        return "sign-in", error.observed_at
    match = _PROVIDER_FAILURE.match(diagnostic)
    return (kind := match and network_kind(match.group())) and (kind, error.observed_at)


def unreachable_lines(screen):
    return [found for line in screen.splitlines() if (found := _refusal_line(UNREACHABLE_ERROR, line))]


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
        backoffs.append((f"usage_probe:{host}", partial(_probe_result, probed_at, failure)))
        if failure and failure.kind == "timeout":
            continue
        probed = [key for agent in due for key in groups[host, agent]]
        backoffs.append((kind, partial(_settle, probed, partial(_transport_outage, failure is not None, probed), now, probed_at)))
        for agent in due:
            keys = groups[host, agent]
            if failure:
                found.update(dict.fromkeys(keys, failure))
                continue
            rows = {key: reading.get((agent, configured[key])) for key in keys}
            found.update(rows)
            backoffs.append((f"{kind}:{agent}", partial(_settle, keys, partial(_outage, rows), now, probed_at)))
    store.record_pass(found, now=now, roster=configured, backoffs=backoffs)


def _probe_result(at, failure, prior, _accepted, _holds):
    return {"checked_at": at, "failure": failure.kind if failure else None,
            "last_good_at": prior.get("last_good_at") if failure else at}


def _waiting(store, kind, now):
    held = store.check_state(kind)["result"] or {}
    return bool(held.get("failures")) and now < held["until"]


def _failure_kind(error):
    if isinstance(error, TimeoutError) or _TRANSPORT_TIMEOUT.search(str(error)):
        return "timeout"
    return network_kind(str(error)) or UNREACHABLE


def _transport_outage(failed, keys, accepted):
    return (any(accepted.get(key) for key in keys) or None) if failed else False


def _outage(rows, accepted):
    if not (taken := [key for key in rows if accepted.get(key)]):
        return None
    return len(taken) == len(rows) and all(isinstance(row, Unreachable) for row in rows.values())


def _settle(keys, outage, now, probed_at, held, accepted, holds):
    if held.get("checked_at") == now:
        return None
    if (failed := outage(accepted)) is None:
        return None
    failures = held.get("failures", 0) + failed
    if not failed and all(holds.get(key) is None for key in keys):
        return {"failures": 0, "until": probed_at, "checked_at": _after(held, now)} if failures else None
    if not failures:
        return None
    until = probed_at + (min(UNREACHABLE_BACKOFF * 2 ** (failures - 1), UNREACHABLE_BACKOFF_MAX) if failed else 0)
    return {"failures": failures, "until": until, "checked_at": _after(held, now), "probed_at": probed_at}


def _after(held, now):
    return max(now, nextafter(held.get("checked_at", now), inf))


def configured_usage(store, machine, *, now=None):
    roster = _configured_accounts(machine)
    return [row for row in store.list_accounts(now=now) if row.key in roster]


def hold_for_quota(store, key, *, resets_at, now=None):
    now = time() if now is None else now
    return now < resets_at and store.record_quota_hold(key, resets_at=resets_at, now=now)


def hold_for_screen_quota(store, key, orca, session, tail, *, seen_at, duration):
    limits, latest = quota_lines(tail)
    digests = [hashlib.sha256(line.encode()).hexdigest() for line in limits]
    output_at = None
    if latest is not None:
        try:
            state = orca.worker_state(session.dispatch, timeout=3, terminal=session.terminal)
            output_at = read_harness(state, seen_at)["output_at"]
        except OrcaError:
            pass
    event_at = output_at if output_at is not None and output_at <= seen_at else seen_at

    def recovered(account):
        return (account.confirmed_at is None and account.observed_at is not None
                and account.observed_at > event_at
                and not account_limit(replace(account, quota_until=None), session.route, seen_at))

    result = {"checked_at": seen_at, "digests": digests, "latest": digests[-1] if latest is not None else None}
    return store.record_quota_hold(key, resets_at=seen_at + duration, now=event_at,
                                   screen=(f"quota_screen:{session.dispatch}", result, recovered))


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
