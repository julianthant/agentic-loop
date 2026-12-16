SETTINGS = ("landing_mode", "landing_batch_prefix", "landing_batch_workflow", "landing_batch_extra_workflows")


def batch_settings(config):
    return {key: config[key] for key in SETTINGS if key in config}


def with_settings(config, saved):
    return {key: value for key, value in config.items() if key not in SETTINGS} | saved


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
    elif configured != mode["settings"]:
        return ("fleet.toml no longer matches the saved batch settings. Restore them, or drain and switch, "
                "before another batch is cut")
    return None
