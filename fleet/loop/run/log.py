import re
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
    "ticket changed",
    "wake cancelled: former lease no longer owns the round",
    "wake cancelled: parking window elapsed",
    "wake cancelled: task branch moved",
    "wake cancelled: terminal gone",
    "waking",
})
SAFE_WAIT_REASONS = frozenset({"tier has no configured routes", "tier has no Claude route",
                               "no recorded author for the reviewed head"})
SAFE_PREFIXES = ("failed: fetch", "failed: merge --ff-only", "skipped: git status failed",
                 "skipped: not a git checkout", "waiting: the claimed seat")
STATE_LABELS = frozenset({"failed", "handoff due", "idle", "moving", "needs a decision", "queued",
                          "released", "resting", "running", "skipped", "started", "waiting"})


def action_state(state):
    if state in SAFE_STATES or re.fullmatch(r"(?:woke|started cold) after [0-9]+ seconds parked", state):
        return state
    if state.startswith("needs a decision: the claim is on ") and state.endswith(
        ", off the loop host, where a goal-first agent cannot start"
    ):
        return "needs a decision: the claim is off the loop host, where a goal-first agent cannot start"
    kind, _, details = state.partition(": ")
    if kind in {"waiting", "resting"}:
        claimed = "the claimed seat: " if details.startswith("the claimed seat: ") else ""
        reasons = [reason for reason in details.removeprefix(claimed).split("; ") if reason in SAFE_WAIT_REASONS]
        if reasons:
            return f"{kind}: {claimed}" + "; ".join(reasons)
    for prefix in SAFE_PREFIXES:
        if state.startswith(prefix + ":"):
            return prefix
    if state.startswith("skipped: on "):
        return "skipped: off base branch"
    if kind == "skipped" and " is inside the checkout at " in details:
        return "skipped: worktree is inside the checkout"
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
                self.directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.directory.mkdir(mode=0o700, exist_ok=True)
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
