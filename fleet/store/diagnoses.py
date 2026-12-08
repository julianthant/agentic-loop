DIAGNOSES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS diagnoses (
        issue INTEGER NOT NULL, round INTEGER NOT NULL, body TEXT NOT NULL,
        dispatch TEXT, terminal TEXT, host TEXT, delivered INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (issue, round)
    )""",
)
ONE = "issue = ? AND round = ?"


def record_diagnosis(store, issue, round_no, body):
    with store._connection:
        store._connection.execute("INSERT OR IGNORE INTO diagnoses (issue, round, body) VALUES (?, ?, ?)",
                                  (issue, round_no, body))


def read_diagnosis(store, issue, round_no):
    return store._connection.execute(f"SELECT * FROM diagnoses WHERE {ONE}", (issue, round_no)).fetchone()


def pending_diagnoses(store):
    return [tuple(row) for row in store._connection.execute(
        "SELECT issue, round FROM diagnoses WHERE NOT delivered ORDER BY issue, round")]


def reserve_diagnosis(store, issue, round_no, coder):
    with store.question_admission():
        current = store._connection.execute(
            "SELECT dispatch, terminal, host FROM leases WHERE issue = ? AND role = 'coder'", (issue,)).fetchone()
        if current is None or tuple(current) != coder or store.replacement_request(coder[0]):
            return None
        reserved = store._connection.execute(
            f"UPDATE diagnoses SET dispatch = ?, terminal = ?, host = ? WHERE {ONE} AND NOT delivered AND dispatch IS NULL",
            (*coder, issue, round_no)).rowcount
        return coder if reserved else None


def release_diagnosis(store, issue, round_no, dispatch):
    with store._connection:
        store._connection.execute(
            f"UPDATE diagnoses SET dispatch = NULL, terminal = NULL, host = NULL WHERE {ONE} AND dispatch = ?",
            (issue, round_no, dispatch))


def settle_diagnosis(store, issue, round_no, dispatch):
    with store._connection:
        store._connection.execute(f"UPDATE diagnoses SET delivered = 1 WHERE {ONE} AND dispatch = ?",
                                  (issue, round_no, dispatch))


def link_diagnosis(store, issue, round_no, body):
    with store._connection:
        store._connection.execute(f"UPDATE diagnoses SET body = ? WHERE {ONE} AND NOT delivered AND dispatch IS NULL",
                                  (body, issue, round_no))
