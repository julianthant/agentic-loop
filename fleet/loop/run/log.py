import re
import sys
from datetime import UTC, date, datetime, timedelta
from threading import Lock

from fleet.accounts.worker_limits import HANDOFF
from fleet.loop.run.runner_host import DIRTY_CHECKOUT, GIT_FAILED, GIT_STEPS, TIME_LIMIT
from fleet.store.accounts import HOST_TIMEOUT

NO_SUCCESSOR = "the incumbent session is stopped and no successor started; the loop restarts the ticket"
UNCONFIRMED_SUCCESSOR = ("the incumbent session is stopped and its successor's start is unconfirmed; "
                         "a retry joins that start")
UNRECORDED_STOP = "the incumbent session may be stopped; its state could not be recorded"
STOP_NOTES = (NO_SUCCESSOR, UNCONFIRMED_SUCCESSOR, UNRECORDED_STOP)
SAFE_STATES = frozenset({
    "skipped: another wake is in progress",
    "skipped: host down",
    "skipped: inbox read could not be confirmed",
    "skipped: lease changed before admission",
    "skipped: local changes",
    "skipped: mail state could not be confirmed",
    "skipped: operator mail is pending or could not be checked",
    "skipped: operator question is pending",
    "skipped: predecessor exit could not be confirmed",
    "skipped: worker is live or its exit is unconfirmed",
    "waiting: host down",
    "waiting: project ticket limit",
    "waiting: project handoff",
    "waiting: mid-merge",
    "waiting: open question",
    "waiting: restart in progress",
    "waiting: the top tier only advises: no coder starts on it",
    "released: held",
    "released: reviewer limit reached",
    "needs a decision: the claimed account is no longer configured or allows no sessions",
    "ticket changed",
    "wake cancelled: former lease no longer owns the round",
    "wake cancelled: parking window elapsed",
    "wake cancelled: task branch moved",
    "wake cancelled: terminal gone",
    "waking",
})
SAFE_REASONS = frozenset({
    HANDOFF,
    "project ticket limit",
    "blocked at startup prompt",
    "account unavailable",
    "no configured account",
    "no free sessions",
    "no recorded author for the reviewed head",
    "quota exhausted",
    "quota hold",
    "same model as the coder",
    "sign-in required",
    "the top tier only advises: no coder starts on it",
    "tier has no Claude route",
    "tier has no configured routes",
    "UI requires a Claude route",
    "unreachable",
    "usage source unavailable",
    "usage-limit stop on the session",
})
SAFE_PREFIXES = ("failed: fetch", "failed: merge --ff-only", "skipped: git status failed",
                 "skipped: not a git checkout", "waiting: the claimed seat")
UNVERIFIED_HEAD = "cannot verify destination HEAD; check the checkout and retry"
MISSING_BASE = "reserved launch has no verified destination HEAD; cannot replay. Ask the operator to run fleet release"
SAFE_JOB_MESSAGES = SAFE_REASONS | {"database is locked", "tracking GET issues: timed out", UNVERIFIED_HEAD, MISSING_BASE}
NAMED_READ_TIMEOUT = re.compile(r"tracking GET issues: HTTP Error 504: issue read timed out waiting for "
                                r"(?:a handler|(?:issue details and links(?: or comments)?|comments)(?: \(#[0-9]+\))?)")
STATE_LABELS = frozenset({"failed", "handoff due", "idle", "moving", "needs a decision", "queued",
                          "released", "resting", "running", "skipped", "started", "starting", "waiting"})
SWITCH_LABELS = frozenset({"idle", "queued", "running", "started", "waiting"})
CODER_COUNT = r"(?:antigravity|claude|codex|grok) [0-9]+"
PERCENT = r"[0-9]+(?:\.[0-9]+)?(?:e[+-][0-9]+)?%"


def safe_reason(blocker):
    if blocker in SAFE_REASONS:
        return blocker
    if blocker.startswith(HOST_TIMEOUT):
        return HOST_TIMEOUT
    for reason in ("usage stale", "usage read failing", "usage read failed"):
        if blocker.startswith(reason + ": "):
            return reason
    _, _, account_reason = blocker.partition(": ")
    if account_reason.startswith("one session at "):
        return "one session at a usage threshold"
    if re.match(r"(?:\S+ )?stopped at ", account_reason):
        return "stopped at a usage threshold"
    if re.fullmatch(r"capacity [0-9]+ used", account_reason):
        return "capacity used"
    return None


def segment_reasons(segment, kind):
    route, _, blockers = segment.partition(": ")
    if re.fullmatch(r"[^\s/:]+/[^\s/:]+/[^\s/:]+", route):
        return list(dict.fromkeys(reason for part in blockers.split(", ") if (reason := safe_reason(part))))
    if kind in SWITCH_LABELS:
        before_target, target, _ = segment.rpartition(", to ")
        if target:
            segment = before_target
        if re.fullmatch(rf".+ {PERCENT}", segment):
            return ["quota exhausted"]
    if kind == "handoff due" and re.fullmatch(rf".+: .+ {PERCENT} >= {PERCENT}", segment):
        return ["usage near the limit"]
    return [reason] if (reason := safe_reason(segment)) else []


FULL_SUITE_STATE = re.compile(r"(?:pass|fail|not run|running|confirming) [0-9a-f]{7}(?=$|[:\n])")
SUITE_KINDS = frozenset({"full suite", "runner wake", "not-run alert", "bug filing"})
FULL_SUITE_WAITS = ("waiting: runner is still occupied", "waiting: runner host unreachable",
                    "waiting: the previous full-suite report is awaiting filing admission")
SAFE_SUITE_REASONS = tuple(re.compile(pattern) for pattern in (
    r"the runner process stopped without a result",
    r"the command could not run \(exit -?[0-9]+\)",
    r"the command exited -?[0-9]+ without a valid result file",
    r"the command exited -?[0-9]+ but its result lists [0-9]+ red files",
    r"the runner checkout is missing",
    r"the runner checkout was still occupied at the deadline",
    r"the runner did not stop after its time limit",
    r"the reservation expired before the runner started",
    r"hosts\.wsl\.environment must name a paired Orca environment",
    r"no orchestrator registered; [0-9]+ wakes? pending",
    r"tracking did not record the full-suite run",
))
RUNNER_REASONS = frozenset({DIRTY_CHECKOUT, *(GIT_FAILED.format(step) for step in GIT_STEPS)})
RUNNER_TIME_LIMIT = re.compile(re.escape(TIME_LIMIT).replace(r"\{\}", "[0-9]+"))
UNREACHABLE = "the runner host is unreachable"


def safe_suite_reason(reason):
    if (reason in RUNNER_REASONS or RUNNER_TIME_LIMIT.fullmatch(reason)
            or any(pattern.fullmatch(reason) for pattern in SAFE_SUITE_REASONS)):
        return reason
    if reason.startswith(UNREACHABLE + ":"):
        return UNREACHABLE
    return None


def failure_message(error):
    return "; ".join((str(error), *getattr(error, "__notes__", ())))


def safe_job_message(message):
    for note in STOP_NOTES:
        if message.endswith(f"; {note}"):
            return f"{safe_job_message(message.removesuffix(f'; {note}'))}; {note}"
    if message in SAFE_JOB_MESSAGES or NAMED_READ_TIMEOUT.fullmatch(message):
        return message
    if message == "tracking has no fresh runs" or message.startswith("tracking has no fresh runs for "):
        return "tracking has no fresh runs"
    if failure := re.match(r"(git (?:fetch|push|merge|status|rev-parse|symbolic-ref) failed):", message):
        return failure[1]
    return "message omitted"


def action_state(state, *, error_class=None, kind=None):
    if state in SAFE_STATES or re.fullmatch(r"(?:woke|started cold) after [0-9]+ seconds parked", state):
        return state
    if re.fullmatch(rf"started; coders {CODER_COUNT}(?:, {CODER_COUNT})+", state):
        return state
    if state.startswith("needs a decision: the claim is on ") and state.endswith(
        ", off the loop host, where a goal-first agent cannot start"
    ):
        return "needs a decision: the claim is off the loop host, where a goal-first agent cannot start"
    suite = kind in SUITE_KINDS
    if suite and (verdict := FULL_SUITE_STATE.match(state)):
        reason = safe_suite_reason(state[verdict.end():].removeprefix(": "))
        return f"{verdict[0]}: {reason}" if reason else verdict[0]
    if suite and (wait := next((prefix for prefix in FULL_SUITE_WAITS if state.startswith(prefix)), None)):
        return wait
    kind, _, details = state.partition(": ")
    if kind == "failed" and error_class:
        message = details.removeprefix(f"{error_class}: ")
        safe = suite and safe_suite_reason(message)
        return f"failed: {error_class}: {safe or safe_job_message(message)}"
    if kind == "failed" and f"skipped: {details}" in SAFE_STATES:
        return state
    if kind in SWITCH_LABELS or kind in {"handoff due", "moving", "resting"}:
        claimed = "the claimed seat: " if details.startswith("the claimed seat: ") else ""
        reasons = [reason for segment in details.removeprefix(claimed).split("; ")
                   for reason in segment_reasons(segment, kind)]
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


def action_line(row):
    state = action_state(row["state"], error_class=row.get("error_class"), kind=row.get("kind"))
    if row["kind"] == "verdict stop" and type(row.get("attempt")) is int and row.get("error_class"):
        state += f" (attempt {row['attempt']})"
    return f"{row['repository']}#{row['issue']} {row['kind']} {row['role']}: {state}"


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
        lines.extend(action_line(row) for row in records if "retry_at" not in row)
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
