import re
from dataclasses import dataclass

from .lease_rows import LeaseNotFound, SessionMismatch

VERDICTS_SCHEMA = (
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


def legacy_verdicts(comments, sha):
    found = []
    for comment in comments:
        lines = (comment.get("body") or "").strip().split("\n")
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

    def reply(self, accepted=True):
        return {"accepted": accepted, "verdict": self.verdict, "sha": self.sha, "findings": self.findings,
                "tier": self.tier, "url": self.url, "routed": bool(self.routed)}


class VerdictConflict(Exception):
    pass


class Verdicts:
    def canonical_verdict(self, repo, issue, sha):
        row = self._connection.execute("SELECT * FROM verdicts WHERE repository = ? AND issue = ? AND sha = ?",
                                       (repo, issue, sha)).fetchone()
        return Verdict(**row) if row else None

    def reviewed_verdict(self, repo, issue, dispatch, terminal):
        row = self._connection.execute(
            "SELECT * FROM verdicts WHERE repository = ? AND issue = ? AND reviewer = ? AND terminal = ? "
            "ORDER BY recorded_at DESC LIMIT 1", (repo, issue, dispatch, terminal)).fetchone()
        return Verdict(**row) if row else None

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
            "INSERT INTO verdicts VALUES (?, ?, ?, ?, ?, ?, ?, 'legacy', NULL, NULL, NULL, ?, 0)",
            (repo, issue, sha, verdict, findings, self._clock(), tier, url))
        return self.canonical_verdict(repo, issue, sha)

    def record_verdict(self, repo, issue, verdict, commit, findings, *, dispatch, terminal, log, legacy=()):
        with self._transaction(immediate=True):
            if replay := self.replay_verdict(repo, issue, commit, dispatch=dispatch, terminal=terminal):
                return replay
            lease = self._connection.execute("SELECT * FROM leases WHERE issue = ? AND role = 'reviewer'",
                                             (issue,)).fetchone()
            if lease is None:
                raise LeaseNotFound(f"No reviewer lease for issue {issue}.")
            if (lease["dispatch"], lease["terminal"]) != (dispatch, terminal):
                raise SessionMismatch(f"Current session does not own the reviewer lease for issue {issue}.")
            if commit and lease["commit"] == commit and (stored := self.canonical_verdict(repo, issue, commit)):
                return stored.reply()
            if not commit or lease["commit"] != commit or lease["stage"] == VERDICT_STAGE:
                self._connection.execute(
                    "INSERT INTO verdict_evidence (repository, issue, sha, verdict, findings, reviewer, reviewed, "
                    "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (repo, issue, commit or "", verdict, findings, dispatch, lease["commit"], self._clock()))
                return {"accepted": False, "verdict": verdict, "sha": commit, "reviewed": lease["commit"]}
            stored = self.adopt_legacy(repo, issue, commit, lease["tier"], legacy)
            if stored is None:
                attempt = self._connection.execute("SELECT request FROM review_attempts WHERE issue = ? AND "
                                                   "dispatch = ?", (issue, dispatch)).fetchone()
                self._connection.execute(
                    "INSERT INTO verdicts VALUES (?, ?, ?, ?, ?, ?, ?, 'review', ?, ?, ?, NULL, 0)",
                    (repo, issue, commit, verdict, findings, self._clock(), lease["tier"], dispatch, terminal,
                     attempt and attempt["request"]))
            else:
                self._connection.execute("UPDATE verdicts SET reviewer = ?, terminal = ? WHERE repository = ? "
                                         "AND issue = ? AND sha = ? AND reviewer IS NULL",
                                         (dispatch, terminal, repo, issue, commit))
            self.set_stage(issue, "reviewer", VERDICT_STAGE, commit)
            session = next(row.session for row in self.list_leases() if row.issue == issue and row.role == "reviewer")
            self._write_event(issue, "reviewer", session, log)
            return self.canonical_verdict(repo, issue, commit).reply()

    def publish_verdict(self, repo, issue, sha, url, *, dispatch=None, terminal=None):
        with self._transaction(immediate=True):
            stored = self.canonical_verdict(repo, issue, sha)
            if stored is None or dispatch is not None and (stored.reviewer, stored.terminal) != (dispatch, terminal):
                raise SessionMismatch(f"This session did not record the verdict for {sha[:7]}.")
            self._connection.execute("UPDATE verdicts SET url = ? WHERE repository = ? AND issue = ? AND sha = ? "
                                     "AND url IS NULL", (url, repo, issue, sha))
            return self.canonical_verdict(repo, issue, sha).reply()

    def _route_verdict(self, repo, issue, sha):
        stored = self.canonical_verdict(repo, issue, sha)
        if stored is None or stored.routed:
            return False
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
