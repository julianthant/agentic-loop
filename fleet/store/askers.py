SEATS = """SELECT issue, role FROM prior_lease_seats WHERE dispatch IN (:asker, :plain)
    UNION SELECT issue, role FROM question_seats WHERE dispatch IN (:asker, :plain) OR terminal IN (:asker, :plain)"""


def asker_seat(connection, asker):
    names = {"asker": asker, "plain": asker.removeprefix("dispatch:")}
    row = connection.execute(
        "SELECT issue, role FROM leases WHERE :plain IN (dispatch, terminal) OR :asker IN (dispatch, terminal) "
        "ORDER BY role != 'coder' LIMIT 1", names).fetchone()
    if row is not None:
        return row["issue"], True
    row = connection.execute(SEATS, names).fetchone()
    if row is None:
        return None
    live = connection.execute("SELECT 1 FROM leases WHERE issue = ? AND role = ?", (row["issue"], row["role"]))
    return row["issue"], live.fetchone() is not None
