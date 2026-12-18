LADDER_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ladder (
        issue INTEGER NOT NULL, tier TEXT NOT NULL, step TEXT NOT NULL,
        ci_rounds INTEGER NOT NULL DEFAULT 0, fix_rounds INTEGER NOT NULL DEFAULT 0, last TEXT,
        updated_at REAL NOT NULL, PRIMARY KEY (issue, tier)
    )""",
)


def ladder_steps(store, issue):
    return {row["tier"]: dict(row) for row in store._connection.execute(
        "SELECT * FROM ladder WHERE issue = ? ORDER BY updated_at, tier", (issue,))}


def clear_ladder(store, issue, tier):
    with store._transaction(immediate=True):
        store._connection.execute("DELETE FROM ladder WHERE issue = ? AND tier = ?", (issue, tier))


def _spent(state, base):
    return max(0, state.ci_rounds - base), max(0, state.fix_rounds - base)


def advise_round(store, state, *, base, notes, last):
    with store._transaction(immediate=True):
        if not store.match_unleased_round(state) or ladder_steps(store, state.issue).get(state.tier):
            return False
        now = store._clock()
        store._connection.execute(
            "INSERT INTO ladder (issue, tier, step, ci_rounds, fix_rounds, last, updated_at) "
            "VALUES (?, ?, 'advised', ?, ?, ?, ?)",
            (state.issue, state.tier, state.ci_rounds, state.fix_rounds, last, now))
        store._connection.execute(
            "UPDATE tickets SET ci_rounds = ?, fix_rounds = ?, notes = ?, updated_at = ? "
            "WHERE repository = ? AND issue = ?", (base, base, notes, now, *state.key))
        return True


def _close_step(store, state, step, base, last):
    ci, fix = _spent(state, base)
    store._connection.execute(
        "UPDATE ladder SET step = ?, ci_rounds = ci_rounds + ?, fix_rounds = fix_rounds + ?, last = ?, "
        "updated_at = ? WHERE issue = ? AND tier = ? AND step = 'advised'",
        (step, ci, fix, last, store._clock(), state.issue, state.tier))


def promote_round(store, state, *, tier, base, notes, last):
    with store._transaction(immediate=True):
        if (not store.match_unleased_round(state)
                or (ladder_steps(store, state.issue).get(state.tier) or {}).get("step") != "advised"):
            return False
        _close_step(store, state, "promoted", base, last)
        store._connection.execute(
            "UPDATE tickets SET tier = ?, ci_rounds = 0, fix_rounds = 0, notes = ?, updated_at = ? "
            "WHERE repository = ? AND issue = ?", (tier, notes, store._clock(), *state.key))
        return True


def fail_round(store, state, *, base, last):
    with store._transaction(immediate=True):
        if (not store.match_unleased_round(state)
                or (ladder_steps(store, state.issue).get(state.tier) or {}).get("step") not in ("advised", "failed")):
            return False
        _close_step(store, state, "failed", base, last)
        return True
