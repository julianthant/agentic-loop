import json
from dataclasses import astuple


def confirm_idle(connection, key, reading, now):
    windows = json.dumps([astuple(window) for window in reading.windows])
    connection.execute(
        """
        UPDATE accounts SET confirmed_at = ?, stale = 0,
            failure = CASE WHEN failure_at > ? THEN failure END, failure_at = CASE WHEN failure_at > ? THEN failure_at END,
            windows = CASE WHEN observed_at IS NULL OR observed_at <= ? THEN ? ELSE windows END,
            observed_at = CASE WHEN observed_at IS NULL OR observed_at <= ? THEN ? ELSE observed_at END
        WHERE (host, agent, account) = (?, ?, ?)
            AND sign_in_held_at IS NULL AND (quota_until IS NULL OR quota_until <= ?)
        """,
        (now, now, now, reading.observed_at, windows, reading.observed_at, reading.observed_at, *astuple(key), now),
    )
