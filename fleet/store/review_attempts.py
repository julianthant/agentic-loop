from dataclasses import dataclass

from .columns import known

ATTEMPTS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS review_attempts (
        issue INTEGER PRIMARY KEY,
        sha TEXT NOT NULL,
        request TEXT NOT NULL,
        owner TEXT NOT NULL CHECK (owner IN ('coder', 'loop')),
        expected TEXT,
        dispatch TEXT,
        phase TEXT NOT NULL CHECK (phase IN ('claimed', 'starting', 'bound'))
    )""",
    "DROP TRIGGER IF EXISTS release_review_claims",
    """CREATE TRIGGER IF NOT EXISTS settle_review_attempts AFTER DELETE ON leases
    WHEN OLD.role = 'reviewer'
    BEGIN
        DELETE FROM review_attempts WHERE issue = OLD.issue AND phase = 'bound' AND dispatch = OLD.dispatch;
    END""",
)


def migrate_attempts(connection):
    table = connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'review_attempts'").fetchone()
    upgrade = table and "'starting'" not in table["sql"]
    if upgrade:
        connection.execute("DROP TRIGGER IF EXISTS settle_review_attempts")
        connection.execute("ALTER TABLE review_attempts RENAME TO review_attempts_v1")
    for statement in ATTEMPTS_SCHEMA:
        connection.execute(statement)
    if upgrade:
        connection.execute(
            "INSERT INTO review_attempts SELECT issue, sha, request, owner, expected, dispatch, "
            "CASE phase WHEN 'claimed' THEN 'starting' ELSE phase END FROM review_attempts_v1 WHERE owner = 'loop'")
        connection.execute("DROP TABLE review_attempts_v1")
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'review_claims'").fetchone():
        connection.execute(
            """INSERT OR IGNORE INTO review_attempts
               SELECT claims.issue, claims.sha, 'legacy:loop:' || claims.sha, 'loop', NULL, leases.dispatch, 'bound'
               FROM review_claims AS claims JOIN leases ON leases.issue = claims.issue AND leases.role = 'reviewer'
               WHERE claims.owner = 'loop'""")
        connection.execute("DROP TABLE review_claims")


@dataclass(frozen=True)
class ReviewAttempt:
    issue: int
    sha: str
    request: str
    owner: str
    expected: str | None
    dispatch: str | None
    phase: str


class ReviewAttempts:
    def review_attempt(self, issue):
        row = self._connection.execute("SELECT * FROM review_attempts WHERE issue = ?", (issue,)).fetchone()
        return ReviewAttempt(**known(ReviewAttempt, row)) if row else None

    def starting_reviews(self, repo):
        return self._connection.execute(
            "SELECT a.issue, COALESCE(t.fix_rounds, 0) FROM review_attempts AS a "
            "LEFT JOIN tickets AS t ON t.issue = a.issue AND t.repository = ? WHERE a.phase = 'starting'",
            (repo,)).fetchall()

    def _claim_attempt(self, issue, sha, request, expected):
        current = self.review_attempt(issue)
        if current is not None and current.phase == "starting":
            return current if (current.sha, current.request, current.expected) == (sha, request, expected) else None
        if current is not None and current.phase == "bound" and current.dispatch != expected:
            return None
        self._connection.execute("INSERT OR REPLACE INTO review_attempts VALUES (?, ?, ?, 'loop', ?, NULL, 'claimed')",
                                 (issue, sha, request, expected))
        return self.review_attempt(issue)

    def _admit_attempt(self, issue, sha, request, expected):
        return self._connection.execute(
            "UPDATE review_attempts SET phase = 'starting' WHERE issue = ? AND sha = ? AND request = ? "
            "AND expected IS ? AND dispatch IS NULL AND phase IN ('claimed', 'starting')",
            (issue, sha, request, expected)).rowcount == 1

    def release_attempt(self, issue, request, *, settled=False):
        with self._transaction(immediate=True):
            return self._connection.execute(
                "DELETE FROM review_attempts WHERE issue = ? AND request = ? AND "
                "(phase = 'claimed' OR (phase = 'starting' AND ?))", (issue, request, settled)).rowcount == 1

    def drop_loop_attempt(self, issue, request):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM review_attempts WHERE issue = ? AND request = ? AND owner = 'loop'",
                                     (issue, request))

    def stop_attempt(self, issue, request, dispatch):
        with self._transaction(immediate=True):
            return self._connection.execute(
                "UPDATE review_attempts SET dispatch = ? WHERE issue = ? AND request = ? "
                "AND phase = 'starting' AND (dispatch IS NULL OR dispatch = ?)",
                (dispatch, issue, request, dispatch)).rowcount == 1

    def bind_attempt(self, issue, request, sha, dispatch):
        return self._connection.execute(
            "UPDATE review_attempts SET phase = 'bound', dispatch = ? WHERE issue = ? AND request = ? AND sha = ? "
            "AND phase = 'starting' AND dispatch IS NULL", (dispatch, issue, request, sha)).rowcount == 1
