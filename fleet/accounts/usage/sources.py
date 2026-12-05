"""Read Orca's account usage snapshot on the host that owns it."""

from fleet.config.machine import orca_target
from fleet.orca.adapter import Orca, run_command
from fleet.store.accounts import UsageReading, UsageWindow


class OrcaUsage:
    def __init__(self, machine, *, runner=run_command):
        self.machine = machine
        self.runner = runner

    def __call__(self, host):
        result = Orca(runner=self.runner, timeout=20, **orca_target(self.machine, host)).call("account", "list")
        limits = _object(_object(result).get("rateLimits"))
        readings = {}
        for agent, row in limits.items():
            if agent.startswith("inactive"):
                continue
            account = _object(result.get(agent)).get("activeAccountId") or "system"
            reading = _reading(row)
            if isinstance(account, str) and reading is not None:
                readings[agent, account] = reading

            others = limits.get(f"inactive{agent[0:1].upper()}{agent[1:]}Accounts")
            for entry in others if isinstance(others, list) else ():
                account = _object(entry).get("accountId")
                reading = _reading(_object(entry).get("rateLimits"))
                if isinstance(account, str) and account and reading is not None:
                    readings.setdefault((agent, account), reading)
        return readings


def _object(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    return type(value) in (int, float) and 0 <= value < float("inf")


def _reading(raw):
    row = _object(raw)
    updated = row.get("updatedAt")
    if row.get("status") != "ok" or not _number(updated) or not updated:
        return None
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
    if windows:
        return UsageReading(updated / 1000, tuple(windows))
    return None
