import json

PENDING_MAX_AGE = 15 * 60


def create(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS seat_reservations (
            request TEXT PRIMARY KEY,
            agent TEXT NOT NULL,
            account TEXT NOT NULL,
            route TEXT NOT NULL,
            slot TEXT,
            dispatch TEXT,
            reserved_at REAL NOT NULL,
            settled_at REAL
        )
    """)
    connection.execute("CREATE TABLE IF NOT EXISTS served_projects (database TEXT PRIMARY KEY)")


def admit(connection, request, key, route, usage, *, occupancy, decide, now, slot=None):
    create(connection)
    live, slots = occupancy(served(connection))
    held = pending(connection, slots, now)
    reason = "account has no usage reading" if usage is None else decide(usage, live + held)
    if not reason:
        connection.execute(
            "INSERT OR IGNORE INTO seat_reservations (request, agent, account, route, slot, reserved_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (request, key.agent, key.account, route, json.dumps(slot), now))
    return reason


def pending(connection, slots, now):
    leased = set(slots.values())
    held = []
    for request, agent, account, route, slot, dispatch, reserved_at in connection.execute(
            "SELECT request, agent, account, route, slot, dispatch, reserved_at FROM seat_reservations "
            "WHERE settled_at IS NULL").fetchall():
        holder = slots.get(tuple(occupant)) if (occupant := json.loads(slot or "null")) else None
        if dispatch in leased or (dispatch and holder not in (None, dispatch)) or now - reserved_at > PENDING_MAX_AGE:
            settle(connection, request, now)
        else:
            held.append((agent, account, route))
    return held


def note_dispatch(connection, request, dispatch):
    connection.execute("UPDATE seat_reservations SET dispatch = ? WHERE request = ?", (dispatch, request))


def settle(connection, request, now):
    connection.execute(
        "UPDATE seat_reservations SET settled_at = ? WHERE request = ? AND settled_at IS NULL", (now, request),
    )


def serve(connection, database):
    connection.execute("INSERT OR IGNORE INTO served_projects VALUES (?)", (str(database),))


def served(connection):
    return [row[0] for row in connection.execute("SELECT database FROM served_projects ORDER BY database")]
