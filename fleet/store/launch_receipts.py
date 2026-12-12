import json
import sqlite3
from contextlib import closing

from .database import connect


def launch_receipt(database, operation):
    try:
        with closing(connect(database, read_only=True)) as connection:
            rows = connection.execute(
                "SELECT row_json FROM agent_session_operations WHERE operation_id = ? LIMIT 2",
                (operation,)).fetchall()
        if len(rows) == 1:
            row = json.loads(rows[0][0])
            if isinstance(row, dict) and row.get("operationId") == operation:
                return row.get("outcome")
    except (sqlite3.Error, ValueError, TypeError):
        return None
