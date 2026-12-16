import hashlib
import re
from functools import partial
from math import inf, nextafter
from os import environ
from time import time

from fleet.accounts.pick import account_limit
from fleet.accounts.usage import hold_for_screen_quota, sign_in_refused, unreachable_lines
from fleet.accounts.usage.sources import network_kind
from fleet.loop.decide import DEAD_AGE, PROMPT_AGE
from fleet.loop.decide.liveness import exited_after_handoff, liveness_action
from fleet.loop.run.custody import GONE, recover_idle_replacement
from fleet.orca.adapter import OrcaError
from fleet.orca.harness import read_harness
from fleet.orca.launch import launched
from fleet.store import Decision, DecisionsStore, lease_activity, open_project
from fleet.store.accounts import BLOCKED_AT_PROMPT, SIGN_IN_REQUIRED, UNREACHABLE, AccountKey

LIMIT_LINES = 15
FIRST_SCREEN_LINES = 60
NO_FIRST_TURN = "no first turn"
QUOTA_HOLD = 60 * 60
BLOCKED_HOLD = 12 * 60 * 60
MANAGED_LEASE_ROUTES = ("claude/", "codex/")
_OPTION_PREFIX = re.compile(r"^(?:[›❯>] *)?(?:\d+\. *)?")
_PROMPTS = {
    "codex": ((
        r"Hooks need review:? \d+ hooks? (?:is|are) new or changed\.?"
        r"(?: Hooks can run outside the sandbox after you trust them\.?)?",
        ("Review hooks", "Trust all and continue", r"Continue without trusting \(hooks won't run\)"),
        r"Press enter to confirm or esc to go back",
    ), (
        r"Folder access [/~…].*?"
        r"(?: Note: You['’]re in a subdirectory of a Git project\."
        r" Trusting will apply to the repository root: [/~…].*?)?"
        r" Trust this folder\? Codex can read, edit, and run files here, subject to your permission settings\.",
        ("Trust and continue", "Back to Agent Command Center"),
        r"enter continue · esc back · ⌃c quit",
    )),
    "claude": ((
        r"(?:Quick safety check: Is this a project you created or one you trust\?"
        r"|Do you trust the files in this folder\?)"
        r"(?: \(Like your own code, a well-known open source project, or work from your team\)\."
        r" If not, take a moment to review what's in this folder first\.)?"
        r"(?: Claude Code'll be able to read, edit, and execute files here\.)?(?: Security guide)?",
        (r"Yes, I trust this folder(?: and its repository)?", r"No, exit(?: Claude Code)?"),
        r"Enter(?: (?:to )?confirm)?(?: [·•])? Esc(?: (?:to )?cancel)?",
    ),),
}
HUNG_PROMPT = ("Your last tool call ran past its declared deadline. Rerun it with a "
               "timeout, or run a long command through fleet watch -- <command> and end your turn.")


def observations(project, leases, orcas, down, accounts, clock, jobs):
    for lease in leases:
        if lease.role == "coder" and lease.exited:
            yield (("exited lease", project.repository, lease.issue, lease.session.dispatch),
                   partial(settle_exited, project, lease))
        host = lease.session.host
        if host in orcas and host not in down:
            yield (("harness", project.repository, lease.issue, lease.role, lease.session.dispatch),
                   partial(observe, orcas[host], project, lease, accounts, clock, jobs=jobs))


def settle_exited(project, lease):
    with open_project(project.database) as store:
        current = next((row for row in store.list_leases()
                        if (row.issue, row.role, row.session) == (lease.issue, lease.role, lease.session)), None)
        if current and exited_after_handoff(current, store.ticket_round(project.repository, lease.issue)):
            store.delete_lease(lease.issue, lease.role, session=lease.session,
                               log=("ended", "exited after its round was handed off"))


def observe(orca, project, lease, accounts, clock, *, jobs=None):
    key = (project.repository, "restart", lease.issue, lease.role, lease.restarts + 1)
    if lease.role == "coder" and (jobs is None or jobs.state(key) != "running"):
        recover_idle_replacement(orca, accounts, project.database, lease)
    try:
        result = orca.worker_state(lease.session.dispatch, terminal=lease.session.terminal)
    except OrcaError as error:
        with open_project(project.database) as store:
            state = store.ticket_round(project.repository, lease.issue)
        if error.code not in GONE or lease.role != "coder" or not state or state.state != "coding":
            raise
        result = {"projection": {"liveness": {"verdict": "exited"}}}
    harness = read_harness(result, clock())
    now = harness["observed_at"]
    dead = lease_activity(harness, now) == "dead"
    with open_project(project.database) as store:
        store.record_harness(lease, harness)
    if dead and lease_activity(lease.harness, now) != "dead":
        accounts.request_check("loop")


def restart_unless_live(orca, project, lease, accounts, clock, restart, account_config, admit):
    if not lease.exited:
        try:
            observe(orca, project, lease, accounts, clock)
        except OrcaError:
            pass

    def work(current):
        with open_project(project.database, accounts=account_config) as store:
            answered = (lease.issue, lease.role) in store.answered_leases()
        if not answered and liveness_action(current, clock(), PROMPT_AGE, DEAD_AGE) != "restart":
            return "skipped: worker is live or its exit is unconfirmed"
        return restart(current)
    return admit(project, lease, work)


def interrupt(orca, project, lease, clock, account_config):
    with open_project(project.database, clock=clock, accounts=account_config) as store:
        current = next((row for row in store.list_leases()
                        if (row.issue, row.role, row.session) == (lease.issue, lease.role, lease.session)), None)
        if current is None or (current.harness or {}).get("turn") != lease.harness["turn"]:
            return
        if "interrupted_at" in lease.harness["turn"] or not store.mark_interrupted(lease):
            return
    session = lease.session
    if not session.dispatch or launched(session.dispatch):
        return "interrupt unavailable: no dispatch"
    orca.interrupt(session.dispatch, session.terminal, HUNG_PROMPT)
    return "interrupt accepted"


def ping_host(host, orca, down, lock, log):
    try:
        orca.ping()
    except Exception:
        with lock:
            newly = host not in down
            down.add(host)
        if newly:
            log(f"fleet loop: host {host} does not answer; skipping it")
        return
    with lock:
        back = host in down
        down.discard(host)
    if back:
        log(f"fleet loop: host {host} answers again")


def screen_stop(orca, lease, accounts, clock):
    try:
        tail = orca.read_tail(lease.session.terminal, lines=LIMIT_LINES)
    except Exception:
        return None
    at = clock()
    lines = unreachable_lines(screen := "\n".join(tail))
    digests = {hashlib.sha256(line.encode()).hexdigest() for line in lines}
    kind = next((kind for line in reversed(lines) if (kind := network_kind(line))), UNREACHABLE)
    if accounts.record_unreachable(account_key(lease.session), at=at, kind=kind,
                                   screen=(f"unreachable_screen:{lease.session.dispatch}", digests)):
        return UNREACHABLE
    if lines:
        return None
    if sign_in_refused(screen, screen=True):
        return SIGN_IN_REQUIRED if accounts.record_sign_in_hold(account_key(lease.session), at=at) else None
    if hold_for_screen_quota(accounts, account_key(lease.session), orca, lease.session, tail,
                             seen_at=at, duration=QUOTA_HOLD):
        return "usage-limit stop on the session"
    return None


def first_turn_seconds():
    try:
        return max(1, int(environ.get("FLEET_FIRST_TURN_SECONDS", "600")))
    except ValueError:
        return 600


def first_screen_stop(orca, lease, accounts, clock, recheck, first):
    session = lease.session
    if (lease.harness or {}).get("turn") is not None:
        return None
    kind = f"first_turn:{session.dispatch}"
    at = clock()
    if first is None:
        accounts.record_check(kind, {"checked_at": at})
        return None
    if at - first["checked_at"] < first_turn_seconds():
        return None
    try:
        tail = orca.read_tail(session.terminal, lines=FIRST_SCREEN_LINES)
    except Exception:
        return None
    prompt = prompt_text(account_key(session).agent, tail)
    current = recheck(lease)
    if current is None or current.session != session or (current.harness or {}).get("turn") is not None:
        return None
    if not prompt:
        flag_no_first_turn(accounts, lease, tail, at, at - first["checked_at"])
        return None
    intent = accounts.record_check(kind, {"checked_at": nextafter(first["checked_at"], inf),
                                         "at": at, "prompt": prompt, "until": at + BLOCKED_HOLD})["result"]
    return finish_blocked_hold(accounts, lease, kind, intent) if "prompt" in intent else BLOCKED_AT_PROMPT


def flag_no_first_turn(accounts, lease, tail, at, waited):
    session = lease.session
    kind = f"no_first_turn:{session.dispatch}"
    if accounts.check_state(kind)["result"] is not None:
        return
    screen = "\n".join([line.rstrip() for line in tail if line.strip()][-LIMIT_LINES:]) or "(blank screen)"
    key = account_key(session)
    DecisionsStore(accounts.path).add(Decision(
        first_screen_decision(lease), NO_FIRST_TURN, lease.repository,
        f"#{lease.issue} {session.account} has had no first turn for {int(waited // 60)} min",
        f"{key.agent} on {key.host} account {session.account} shows:\n{screen}\n"
        "Fleet did not recognise this screen, so it held no account and moved no ticket. "
        "Check the session by hand.", at))
    accounts.record_check(kind, {"checked_at": at})


def first_screen_decision(lease):
    return f"{lease.repository}#{lease.issue}:blocked:{lease.session.dispatch}"


def finish_blocked_hold(accounts, lease, kind, intent):
    session = lease.session
    key = account_key(session)
    at, until = intent["at"], intent["until"]
    if not accounts.record_blocked_hold(key, at=at, until=until):
        return None
    DecisionsStore(accounts.path).add(Decision(
        first_screen_decision(lease), "blocked", lease.repository,
        f"#{lease.issue} {session.account} stopped at a startup prompt with no first turn",
        f"{key.agent} on {key.host} account {session.account} shows:\n{intent['prompt']}\n"
        f"Dismiss it in that CLI by hand; the account is held for {BLOCKED_HOLD // 3600}h.", at),
        replaces=NO_FIRST_TURN)
    accounts.record_check(kind, {"checked_at": at, "until": until})
    return BLOCKED_AT_PROMPT


def prompt_text(agent, tail):
    lines = [line for raw in tail if (line := " ".join(raw.strip(" \t│╭╮╰╯─").split()))]
    return next((text for prompt in _PROMPTS[agent] if (text := _dialog(lines, *prompt))), None)


def _dialog(lines, title, options, hint):
    if lines and re.fullmatch(hint, lines[-1], re.IGNORECASE):
        lines = lines[:-1]
    menu = lines[-len(options):]
    if len(menu) != len(options) or not all(
        re.fullmatch(option, _OPTION_PREFIX.sub("", line), re.IGNORECASE) for option, line in zip(options, menu)
    ):
        return None
    end = len(lines) - len(options)
    for start in range(end - 1, -1, -1):
        if re.fullmatch(title, " ".join(lines[start:end]), re.IGNORECASE):
            return "\n".join(lines[start:])
    return None


def account_key(session):
    return AccountKey(session.host, session.route.split("/")[0], session.account)


def switch_reason(orca, store, lease, account, now, *, dead, terminated=None, recheck=None, clock=time):
    managed = lease.role == "coder" and lease.session.route.startswith(MANAGED_LEASE_ROUTES)
    kind = f"first_turn:{lease.session.dispatch}"
    first = store.check_state(kind)["result"] if managed else None
    recorded = first is not None and first.get("until") is not None
    if recorded:
        stopped = finish_blocked_hold(store, lease, kind, first) if "prompt" in first else BLOCKED_AT_PROMPT
        if stopped == BLOCKED_AT_PROMPT and (lease.harness or {}).get("turn") is None:
            return stopped
    reason = account and account_limit(account, lease.session.route, now)
    stopped = screen_stop(orca, lease, store, clock) if not reason and not dead else None
    if stopped == SIGN_IN_REQUIRED:
        return stopped
    if stopped == UNREACHABLE:
        return stopped
    if (managed and not recorded and not reason and not stopped and recheck is not None
            and not (dead if terminated is None else terminated)):
        stopped = first_screen_stop(orca, lease, store, clock, recheck, first)
    if not dead or reason == SIGN_IN_REQUIRED:
        return reason or stopped
    return stopped if stopped == BLOCKED_AT_PROMPT else None
