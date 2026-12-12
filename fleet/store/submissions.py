"""Serialize revocation of one replacement with its Orca submission."""

from pathlib import Path
from uuid import NAMESPACE_URL, uuid5


def submission_lock(database, dispatch):
    from fleet.orca.custody import host_lock

    identity = uuid5(NAMESPACE_URL, f"{Path(database).resolve()}:{dispatch}")
    return host_lock(f"submission-{identity}", blocking=False)


def guard_submissions(connection, database):
    def submitting(dispatch):
        try:
            with submission_lock(database, dispatch):
                return False
        except BlockingIOError:
            return True

    connection.create_function("submitting", 1, submitting)
    # Lease deletion, transfer and explicit cancellation all remove this row.
    connection.execute("""CREATE TEMP TRIGGER protect_submission BEFORE DELETE ON main.question_replacements
                          WHEN submitting(OLD.dispatch)
                          BEGIN SELECT RAISE(ABORT, 'replacement submission in progress'); END""")
