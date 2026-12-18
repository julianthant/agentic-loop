import re
from dataclasses import dataclass

from fleet.post_signature import unsigned

from .columns import known
from .lease_rows import LeaseNotFound, SessionMismatch

VERDICTS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS legacy_verdict_receipts (
        repository TEXT NOT NULL, issue INTEGER NOT NULL, dispatch TEXT NOT NULL, terminal TEXT NOT NULL,
        sha TEXT NOT NULL, url TEXT NOT NULL, PRIMARY KEY (repository, issue, dispatch, terminal))""",
    """CREATE TABLE IF NOT EXISTS verdicts (
        repository TEXT NOT NULL,
        issue INTEGER NOT NULL,
        sha TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK (verdict IN ('PUSH', 'FIX')),
        findings TEXT NOT NULL,
        recorded_at REAL NOT NULL,
        tier TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('review', 'legacy')),
        reviewer TEXT,
        terminal TEXT,
        request TEXT,
        url TEXT,
        routed INTEGER NOT NULL DEFAULT 0,
        post_started REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (repository, issue, sha)
    )""",
    """CREATE TABLE IF NOT EXISTS verdict_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repository TEXT NOT NULL,
        issue INTEGER NOT NULL,
        sha TEXT NOT NULL,
        verdict TEXT NOT NULL,
        findings TEXT NOT NULL,
        reviewer TEXT,
        reviewed TEXT,
        recorded_at REAL NOT NULL
    )""",
)
VERDICT_STAGE = "Verdict"
HEADING = re.compile(r"REVIEW VERDICT: (PUSH|FIX) ([0-9a-f]{40})\s*$")


def migrate_verdicts(connection):
    columns = [row["name"] for row in connection.execute("PRAGMA table_info(verdicts)")]
    if columns and "source" not in columns:
        connection.execute("ALTER TABLE verdicts RENAME TO verdicts_v1")
    for statement in VERDICTS_SCHEMA:
        connection.execute(statement)
    if columns and "source" not in columns:
        connection.execute("INSERT INTO verdict_evidence (repository, issue, sha, verdict, findings, recorded_at) "
                           "SELECT repository, issue, sha, verdict, findings, recorded_at FROM verdicts_v1")
        connection.execute("DROP TABLE verdicts_v1")
    elif columns and "post_started" not in columns:
        connection.execute("ALTER TABLE verdicts ADD COLUMN post_started REAL NOT NULL DEFAULT 0")


def legacy_verdicts(comments, sha):
    found = []
    for comment in comments:
        lines = unsigned(comment.get("body")).strip().split("\n")
        match = HEADING.match(lines[0].strip())
        if not match or match[2] != sha:
            continue
        rest = lines[1:]
        if rest and rest[0].startswith("Tier:"):
            rest = rest[1:]
        found.append((match[1], "\n".join(rest).strip(), comment.get("html_url")))
    return found


def verdict_body(verdict):
    return f"REVIEW VERDICT: {verdict.verdict} {verdict.sha}\nTier: {verdict.tier}\n\n{verdict.findings}"


def publication_hold(sha):
    return f"Verdict publication for {sha[:7]} is unconfirmed. Verify the issue comment before routing."


@dataclass(frozen=True)
class Verdict:
    repository: str
    issue: int
    sha: str
    verdict: str
    findings: str
    recorded_at: float
    tier: str
    source: str
    reviewer: str | None
    terminal: str | None
    request: str | None
    url: str | None
    routed: int
    post_started: float

    def reply(self, accepted=True):
        return {"accepted": accepted, "verdict": self.verdict, "sha": self.sha, "findings": self.findings,
                "tier": self.tier, "url": self.url, "routed": bool(self.routed)}


class VerdictConflict(Exception):
    pass


class Verdicts:
    def save_legacy_receipt(self, repo, issue, dispatch, terminal, sha, url):
        self._connection.execute("INSERT INTO legacy_verdict_receipts VALUES (?, ?, ?, ?, ?, ?)",
                                 (repo, issue, dispatch, terminal, sha, url))

    def published_verdict_url(self, repo, issue, dispatch, terminal):
        if receipt := self.reviewed_verdict(repo, issue, dispatch, terminal):
            return receipt.url
        row = self._connection.execute("""
            SELECT url FROM legacy_verdict_receipts
            WHERE repository = ? AND issue = ? AND dispatch = ? AND terminal = ?""",
            (repo, issue, dispatch, terminal)).fetchone()
        return row and row[0]

    def canonical_verdict(self, repo, issue, sha):
        row = self._connection.execute("SELECT * FROM verdicts WHERE repository = ? AND issue = ? AND sha = ?",
                                       (repo, issue, sha)).fetchone()
        return Verdict(**known(Verdict, row)) if row else None

    def reviewer_route(self, verdict):
        row = verdict.reviewer and self._connection.execute(
            "SELECT route FROM events WHERE issue = ? AND role = 'reviewer' AND dispatch = ? ORDER BY id DESC LIMIT 1",
            (verdict.issue, verdict.reviewer)).fetchone()
        return row[0] if row else None

    def posted_review(self, repo, issue, sha, session):
        verdict = self.canonical_verdict(repo, issue, sha)
        if not verdict or (verdict.reviewer, verdict.terminal) != (session.dispatch, session.terminal):
            return False
        return self._connection.execute(
            "SELECT 1 FROM events WHERE issue = ? AND role = 'reviewer' AND dispatch = ? AND kind = 'verdict_posted'",
            (issue, session.dispatch)).fetchone() is not None

    def reviewed_verdict(self, repo, issue, dispatch, terminal):
        row = self._connection.execute(
            "SELECT * FROM verdicts WHERE repository = ? AND issue = ? AND reviewer = ? AND terminal = ? "
            "ORDER BY recorded_at DESC LIMIT 1", (repo, issue, dispatch, terminal)).fetchone()
        return Verdict(**known(Verdict, row)) if row else None

    def replay_verdict(self, repo, issue, commit, *, dispatch, terminal):
        stored = (self.canonical_verdict(repo, issue, commit) if commit
                  else self.reviewed_verdict(repo, issue, dispatch, terminal))
        if stored and (stored.reviewer, stored.terminal) == (dispatch, terminal):
            return stored.reply()
        return None

    def adopt_legacy(self, repo, issue, sha, tier, legacy):
        if self.canonical_verdict(repo, issue, sha) or not legacy:
            return self.canonical_verdict(repo, issue, sha)
        if len({(verdict, findings) for verdict, findings, _ in legacy}) > 1:
            raise VerdictConflict(f"Trusted comments disagree on the verdict for {sha[:7]}: choose one.")
        verdict, findings, url = legacy[0]
        self._connection.execute(
            "INSERT INTO verdicts VALUES (?, ?, ?, ?, ?, ?, ?, 'legacy', NULL, NULL, NULL, ?, 0, 0)",
            (repo, issue, sha, verdict, findings, self._clock(), tier, url))
        return self.canonical_verdict(repo, issue, sha)

    def record_verdict(self, repo, issue, verdict, commit, findings, *, dispatch, terminal, log):
        with self._transaction(immediate=True):
            lease = self._connection.execute("SELECT * FROM leases WHERE issue = ? AND role = 'reviewer'",
                                             (issue,)).fetchone()
            if lease is None:
                raise LeaseNotFound(f"No reviewer lease for issue {issue}.")
            if (lease["dispatch"], lease["terminal"]) != (dispatch, terminal):
                raise SessionMismatch(f"Current session does not own the reviewer lease for issue {issue}.")
            if replay := self.replay_verdict(repo, issue, commit, dispatch=dispatch, terminal=terminal):
                return replay
            attempt = self.review_attempt(issue)
            if not attempt or (attempt.phase, attempt.dispatch, attempt.sha) != ("bound", dispatch, lease["commit"]):
                current = self.ticket_round(repo, issue)
                if current and current.state == "reviewing" and current.head_sha == lease["commit"]:
                    raise SessionMismatch(f"This loop reviewer has no bound review attempt for issue {issue}.")
                return {"legacy": True}
            if not commit or lease["commit"] != commit or lease["stage"] == VERDICT_STAGE:
                self._connection.execute(
                    "INSERT INTO verdict_evidence (repository, issue, sha, verdict, findings, reviewer, reviewed, "
                    "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (repo, issue, commit or "", verdict, findings, dispatch, lease["commit"], self._clock()))
                return {"accepted": False, "verdict": verdict, "sha": commit, "reviewed": lease["commit"]}
            self._connection.execute(
                "INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?, ?, ?, ?, ?, 'review', ?, ?, ?, NULL, 0, 0)",
                (repo, issue, commit, verdict, findings, self._clock(), lease["tier"], dispatch, terminal, attempt.request))
            self.set_stage(issue, "reviewer", VERDICT_STAGE, commit)
            session = next(row.session for row in self.list_leases() if row.issue == issue and row.role == "reviewer")
            self._write_event(issue, "reviewer", session, log)
            return self.canonical_verdict(repo, issue, commit).reply()

    def mark_verdict_post(self, repo, issue, sha, sent_at):
        with self._transaction(immediate=True):
            self._connection.execute("UPDATE verdicts SET post_started = ? WHERE repository = ? AND issue = ? AND sha = ? "
                                     "AND url IS NULL", (sent_at, repo, issue, sha))

    def publish_verdict(self, repo, issue, sha, url):
        with self._transaction(immediate=True):
            self._connection.execute("UPDATE verdicts SET url = ? WHERE repository = ? AND issue = ? AND sha = ? "
                                     "AND url IS NULL", (url, repo, issue, sha))
            self._connection.execute("UPDATE tickets SET blocked = NULL WHERE repository = ? AND issue = ? AND head_sha = ? "
                                     "AND blocked = ?", (repo, issue, sha, publication_hold(sha)))

    def _route_verdict(self, repo, issue, sha):
        stored = self.canonical_verdict(repo, issue, sha)
        if stored is None:
            return False
        if stored.routed:
            return self.adopt_released_verdict(repo, issue, sha, stored)
        fix = stored.verdict == "FIX"
        routed = self._connection.execute(
            "UPDATE tickets SET state = ?, fix_rounds = fix_rounds + ?, notes = ?, updated_at = ? "
            "WHERE repository = ? AND issue = ? AND head_sha = ? AND state IN ('ci_green', 'reviewing')",
            ("fix" if fix else "push", int(fix), stored.findings if fix else None, self._clock(), repo, issue, sha),
        ).rowcount == 1
        if routed:
            self._connection.execute("UPDATE verdicts SET routed = 1 WHERE repository = ? AND issue = ? AND sha = ?",
                                     (repo, issue, sha))
        return routed
