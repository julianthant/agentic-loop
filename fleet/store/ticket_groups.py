import json

from .errors import StoreError
from .lease_rows import LeaseExists


def create_groups(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS ticket_groups (
        leader INTEGER PRIMARY KEY, plan TEXT NOT NULL)""")
    for table in ("owned", "leases", "tickets"):
        connection.execute(f"""CREATE TRIGGER IF NOT EXISTS release_group_{table} AFTER DELETE ON {table}
            WHEN NOT EXISTS (SELECT 1 FROM owned WHERE issue = OLD.issue)
             AND NOT EXISTS (SELECT 1 FROM leases WHERE issue = OLD.issue)
             AND NOT EXISTS (SELECT 1 FROM tickets WHERE issue = OLD.issue)
            BEGIN DELETE FROM ticket_groups WHERE leader = OLD.issue; END""")


def assignments(store):
    result = {}
    for row in store._connection.execute("SELECT plan FROM ticket_groups"):
        plan = json.loads(row[0])
        for number in plan["issues"]:
            result[number] = plan
    return result


def require_leader(store, issue):
    plan = assignments(store).get(issue)
    if plan and plan["issues"][0] != issue:
        raise LeaseExists(f"Issue #{issue} belongs to ticket #{plan['issues'][0]}")


def reserve(store, plan):
    leader, *siblings = plan["issues"]
    with store._transaction(immediate=True):
        pins = assignments(store)
        if any(number in pins and pins[number] != plan for number in plan["issues"]):
            raise StoreError("Ticket membership changed during dispatch")
        busy = {row[0] for row in store._connection.execute("SELECT issue FROM leases UNION SELECT issue FROM tickets UNION SELECT issue FROM owned")}
        if busy.intersection(siblings) or leader in busy and leader not in pins:
            raise StoreError("Another worker or round owns a member of this ticket")
        store._connection.execute("INSERT OR IGNORE INTO ticket_groups VALUES (?, ?)", (leader, json.dumps(plan)))


def cancel_unused(store, leader):
    with store._transaction(immediate=True):
        store._connection.execute("""DELETE FROM ticket_groups WHERE leader = ?
            AND NOT EXISTS (SELECT 1 FROM owned WHERE issue = leader)
            AND NOT EXISTS (SELECT 1 FROM leases WHERE issue = leader)
            AND NOT EXISTS (SELECT 1 FROM tickets WHERE issue = leader)""", (leader,))
