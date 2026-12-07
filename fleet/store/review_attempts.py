from dataclasses import dataclass

ATTEMPTS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS review_attempts (
        issue INTEGER PRIMARY KEY,
        sha TEXT NOT NULL,
        request TEXT NOT NULL,
        owner TEXT NOT NULL CHECK (owner IN ('coder', 'loop')),
        expected TEXT,
        dispatch TEXT,
        phase TEXT NOT NULL CHECK (phase IN ('claimed', 'bound'))
    )""",
    "DROP TRIGGER IF EXISTS release_review_claims",
    """CREATE TRIGGER IF NOT EXISTS settle_review_attempts AFTER DELETE ON leases
    WHEN OLD.role = 'reviewer'
    BEGIN
        DELETE FROM review_attempts WHERE issue = OLD.issue AND phase = 'bound' AND dispatch = OLD.dispatch;
    END""",
)


def migrate_attempts(connection):
    for statement in ATTEMPTS_SCHEMA:
        connection.execute(statement)
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'review_claims'").fetchone():
        connection.execute(
            """INSERT OR IGNORE INTO review_attempts
               SELECT claims.issue, claims.sha, 'legacy:' || claims.owner || ':' || claims.sha,
                      CASE WHEN claims.owner = 'loop' THEN 'loop' ELSE 'coder' END, NULL, leases.dispatch, 'bound'
               FROM review_claims AS claims JOIN leases ON leases.issue = claims.issue AND leases.role = 'reviewer'""")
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
        return ReviewAttempt(**row) if row else None

    def _claim_attempt(self, issue, sha, request, owner, expected=None):
        current = self.review_attempt(issue)
        if current is not None:
            if current.phase == "claimed" and (current.owner, current.sha) == (owner, sha):
                self._connection.execute("UPDATE review_attempts SET expected = ? WHERE issue = ?", (expected, issue))
                return self.review_attempt(issue)
            if not (current.phase == "bound" and expected is not None and current.dispatch == expected):
                return None
        elif expected is None and self._connection.execute(
                "SELECT 1 FROM leases WHERE issue = ? AND role = 'reviewer'", (issue,)).fetchone():
            return None
        self._connection.execute("INSERT OR REPLACE INTO review_attempts VALUES (?, ?, ?, ?, ?, NULL, 'claimed')",
                                 (issue, sha, request, owner, expected))
        return self.review_attempt(issue)

    def claim_coder_review(self, issue, sha, request, *, dispatch, terminal, expected=None):
        with self._transaction(immediate=True):
            with self.owned_lease(issue, "coder", dispatch=dispatch, terminal=terminal):
                pass
            if expected is not None and not self._connection.execute(
                    "SELECT 1 FROM leases WHERE issue = ? AND role = 'reviewer' AND dispatch = ?",
                    (issue, expected)).fetchone():
                return None
            return self._claim_attempt(issue, sha, request, "coder", expected)

    def release_attempt(self, issue, request):
        with self._transaction(immediate=True):
            return self._connection.execute(
                "DELETE FROM review_attempts WHERE issue = ? AND request = ? AND phase = 'claimed'",
                (issue, request)).rowcount == 1

    def bind_attempt(self, issue, request, sha, dispatch):
        if request is None:
            return self.review_attempt(issue) is None
        return self._connection.execute(
            "UPDATE review_attempts SET phase = 'bound', dispatch = ? WHERE issue = ? AND request = ? AND sha = ? "
            "AND phase = 'claimed'", (dispatch, issue, request, sha)).rowcount == 1
