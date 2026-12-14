import json

BLOCKER_SCHEMA = """CREATE TABLE IF NOT EXISTS blocker_receipts (
    issue INTEGER PRIMARY KEY, state TEXT NOT NULL
)"""


def blocker_receipts(store, number):
    row = store._connection.execute("SELECT state FROM blocker_receipts WHERE issue = ?", (number,)).fetchone()
    return json.loads(row[0]) if row else {"writers": {}}


def save_blocker_receipts(store, number, state):
    with store._transaction():
        store._connection.execute(
            """INSERT INTO blocker_receipts VALUES (?, ?)
               ON CONFLICT(issue) DO UPDATE SET state = excluded.state""", (number, json.dumps(state)))
