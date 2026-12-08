import sys
from datetime import UTC, date, datetime, timedelta
from threading import Lock


SAFE_STATES = frozenset({
    "skipped: another wake is in progress",
    "skipped: host down",
    "skipped: lease changed before admission",
    "skipped: local changes",
    "skipped: mail state could not be confirmed",
    "skipped: operator mail is pending or could not be checked",
    "skipped: operator question is pending",
    "skipped: worker is live or its exit is unconfirmed",
    "waiting: host down",
    "waiting: mid-merge",
    "waiting: open question",
    "waiting: restart in progress",
    "waiting: the top tier only advises: no coder starts on it",
    "released: held",
    "needs a decision: the claimed account is no longer configured or allows no sessions",
})
SAFE_PREFIXES = ("failed: fetch", "failed: merge --ff-only", "skipped: git status failed",
                 "skipped: not a git checkout", "waiting: the claimed seat")
STATE_LABELS = frozenset({"failed", "handoff due", "idle", "moving", "needs a decision", "queued",
                          "released", "resting", "running", "skipped", "started", "waiting"})


def action_state(state):
    # Detailed states can contain account names or unrestricted command output.
    if state in SAFE_STATES:
        return state
    for prefix in SAFE_PREFIXES:
        if state.startswith(prefix + ":"):
            return prefix
    if state.startswith("skipped: on "):
        return "skipped: off base branch"
    if state.startswith("waiting: unknown tier "):
        return "waiting: unknown tier"
    label = state.split(";", 1)[0].split(":", 1)[0]
    if label.startswith("started cold after "):
        return "started cold"
    return label if label in STATE_LABELS else "state details omitted"


def record_check(accounts, result, log_actions):
    accounts.record_check("loop", result)
    if log_actions is not None:
        log_actions(result["actions"])


class LoopLog:
    def __init__(self, directory):
        self.directory = directory / "loop-logs"
        self._lock = Lock()
        self._pruned_on = None

    def __call__(self, message, *, file=None):
        print(message, file=file)
        self.append(message)

    def actions(self, records):
        lines = [f"fleet loop: check with {len(records)} actions"]
        lines.extend(f"{row['repository']}#{row['issue']} {row['kind']} {row['role']}: {action_state(row['state'])}"
                     for row in records)
        self.append("\n".join(lines))

    def append(self, message):
        with self._lock:
            now = datetime.now(UTC)
            day = now.date()
            stamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                with (self.directory / f"{day}.log").open("a", encoding="utf-8", errors="backslashreplace") as log:
                    log.writelines(f"{stamp} {line}\n" for line in message.splitlines())
                if day != self._pruned_on:
                    self._prune(day - timedelta(days=14))
                    self._pruned_on = day
            except OSError as error:
                print(f"fleet loop: log file unavailable: {error.strerror}", file=sys.stderr)

    def _prune(self, cutoff):
        for path in self.directory.glob("*.log"):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if day < cutoff and path.stem == day.isoformat() and path.is_file():
                path.unlink(missing_ok=True)
