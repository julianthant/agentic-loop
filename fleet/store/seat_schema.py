LEASE_SEAT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS prior_lease_seats (
        issue INTEGER NOT NULL, role TEXT NOT NULL, dispatch TEXT NOT NULL, PRIMARY KEY (issue, role, dispatch)
    )""",
    """CREATE TRIGGER IF NOT EXISTS remember_replaced_seat AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN INSERT OR IGNORE INTO prior_lease_seats VALUES (OLD.issue, OLD.role, OLD.dispatch); END""",
    """CREATE TRIGGER IF NOT EXISTS remember_closed_seat AFTER DELETE ON leases
    BEGIN INSERT OR IGNORE INTO prior_lease_seats VALUES (OLD.issue, OLD.role, OLD.dispatch); END""",
    """CREATE TABLE IF NOT EXISTS lease_seat_origins (
        dispatch TEXT PRIMARY KEY, host TEXT NOT NULL, account TEXT NOT NULL, route TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS displaced_seats (
        dispatch TEXT PRIMARY KEY, terminal TEXT NOT NULL, host TEXT NOT NULL, account TEXT NOT NULL,
        route TEXT NOT NULL
    )""",
    """CREATE TRIGGER IF NOT EXISTS remember_seat_origin AFTER INSERT ON leases
    BEGIN INSERT OR IGNORE INTO lease_seat_origins VALUES (NEW.dispatch, NEW.host, NEW.account, NEW.route); END""",
    """CREATE TRIGGER IF NOT EXISTS keep_displaced_seat AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN
        INSERT OR IGNORE INTO lease_seat_origins VALUES (OLD.dispatch, OLD.host, OLD.account, OLD.route);
        INSERT OR IGNORE INTO lease_seat_origins VALUES (NEW.dispatch, NEW.host, NEW.account, NEW.route);
        INSERT OR IGNORE INTO displaced_seats
            SELECT dispatch, OLD.terminal, host, account, route FROM lease_seat_origins WHERE dispatch = OLD.dispatch;
    END""",
    "INSERT OR IGNORE INTO lease_seat_origins SELECT dispatch, host, account, route FROM leases",
)


HOSTLESS_LAUNCH = "agent launch receipt lacks an execution host"


def backfill_execution_host(connection, host, execution_host):
    connection.execute("""UPDATE seat_reservations SET execution_host = ?,
        uncertain = CASE WHEN uncertain = ? THEN NULL ELSE uncertain END
        WHERE host = ? AND COALESCE(execution_host, '') = ''""", (execution_host, HOSTLESS_LAUNCH, host))
