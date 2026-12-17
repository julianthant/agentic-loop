from fleet.config.project import BATCH_KEYS
from fleet.loop.decide import held_or_nonwork

HANDED_BACK = ("ci_pending", "ci_green")


def batch_settings(config):
    return {key: config[key] for key in BATCH_KEYS if key in config}


def chosen(mode, members):
    if mode is None or mode["phase"] != "cutover":
        return members
    pinned = dict(mode["cutover"]["heads"])
    named = [member for member in members if member["issue"] is not None and member["head"] == pinned.get(member["issue"])]
    return named if len(named) == len(pinned) else []


def paused_work(mode, pending, holders):
    if mode["phase"] == "draining" and mode["mode"] == "serial":
        return [state for state in pending if state.state in ("landing", "landing_check")
                or state.state == "push" and state.key in holders]
    if mode["phase"] == "cutover" and not mode["cutover"]["generation"]:
        return [state for state in pending if state.state in ("push", "landing") and may_prepare(mode, state, True)]
    return []


def pinned_checks(mode, states, tickets):
    if mode["phase"] != "cutover" or mode["cutover"]["generation"]:
        return []
    return [state for issue, state in sorted(states.items()) if state.state in HANDED_BACK and not state.blocked
            and [issue, state.head_sha] in mode["cutover"]["heads"]
            and (ticket := tickets.get(issue)) is not None and ticket.open and not held_or_nonwork(ticket)]


def closed_work(mode, states, tickets, holders):
    if mode["phase"] != "draining" or mode["mode"] != "serial":
        return []
    return [state for issue, state in states.items() if not state.blocked
            and (state.state in ("landing", "landing_check") or state.key in holders)
            and (issue not in tickets or not tickets[issue].open)]


def may_prepare(mode, state, paused):
    if state.state == "landing_check":
        return not paused
    if mode["phase"] == "cutover":
        return [state.issue, state.head_sha] in mode["cutover"]["heads"]
    return mode["phase"] == "steady" and not paused


def mode_problem(mode, configured, active):
    if active or mode["mode"] != "batch" or mode["phase"] == "draining":
        return None
    if mode["phase"] == "cutover":
        if mode["cutover"]["generation"]:
            return ("the first batch ended, but its cutover head and fleet.toml settings are not both on the base checkout. "
                    "Drain, then switch again or return to serial")
        if configured is None:
            return ("fleet.toml does not load, or names another repository or base branch, so the first batch is not cut. "
                    "Fix it, or drain and return to serial")
    elif configured != mode["settings"]:
        return ("fleet.toml no longer matches the saved batch settings. Restore them, or drain and switch, "
                "before another batch is cut")
    return None
