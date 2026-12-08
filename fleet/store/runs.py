import json
import re
import sqlite3
from contextlib import closing
from hashlib import sha256
from time import time

from .errors import StoreError

KEPT = 50
FIELDS = ("id", "sha", "started_at", "duration", "outcome", "reason", "red", "log")
SCHEMA = """CREATE TABLE IF NOT EXISTS full_suite_runs (
    id TEXT PRIMARY KEY, sha TEXT NOT NULL, started_at REAL NOT NULL, duration REAL NOT NULL,
    outcome TEXT NOT NULL, reason TEXT, red TEXT NOT NULL, log TEXT)"""


PENDING = """CREATE TABLE IF NOT EXISTS full_suite_pending (
    slot INTEGER PRIMARY KEY CHECK (slot = 1), id TEXT NOT NULL,
    sha TEXT NOT NULL, started_at REAL NOT NULL, deadline REAL NOT NULL)"""
PAGES = """CREATE TABLE IF NOT EXISTS full_suite_pages (
    id TEXT NOT NULL, page INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY (id, page))"""
CONFIRMATION = """CREATE TABLE IF NOT EXISTS full_suite_confirmation (
    id TEXT PRIMARY KEY, run TEXT NOT NULL, comparison TEXT NOT NULL, deadline REAL NOT NULL)"""
COMPARISONS = """CREATE TABLE IF NOT EXISTS full_suite_comparisons (
    id TEXT PRIMARY KEY, comparison TEXT NOT NULL)"""
GREEN = """CREATE TABLE IF NOT EXISTS full_suite_green (path TEXT PRIMARY KEY, sha TEXT NOT NULL)"""
BASE = """CREATE TABLE IF NOT EXISTS full_suite_base (
    slot INTEGER PRIMARY KEY CHECK (slot = 1), sha TEXT NOT NULL, red_paths TEXT NOT NULL)"""
OUTBOX = """CREATE TABLE IF NOT EXISTS full_suite_outbox (
    position INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, sha TEXT NOT NULL, comparison TEXT NOT NULL)"""
FILED = """CREATE TABLE IF NOT EXISTS full_suite_filed (id TEXT NOT NULL, step TEXT NOT NULL, PRIMARY KEY (id, step))"""
BUGS = """CREATE TABLE IF NOT EXISTS full_suite_bugs (
    key TEXT PRIMARY KEY, path TEXT NOT NULL, issue INTEGER, stage TEXT NOT NULL, origin TEXT NOT NULL,
    identity TEXT NOT NULL)"""
EVIDENCE = """CREATE TABLE IF NOT EXISTS full_suite_evidence (
    id TEXT PRIMARY KEY, digest TEXT, problem TEXT)"""
TRIPS = """CREATE TABLE IF NOT EXISTS full_suite_trips (
    id TEXT PRIMARY KEY, sha TEXT NOT NULL, reason TEXT NOT NULL, day INTEGER, active INTEGER NOT NULL,
    woken INTEGER NOT NULL DEFAULT 0)"""
ADMISSION = """CREATE TABLE IF NOT EXISTS full_suite_admission (position INTEGER PRIMARY KEY)"""
ADMISSION_GREEN = """CREATE TABLE IF NOT EXISTS full_suite_admission_green (
    id TEXT PRIMARY KEY, paths TEXT NOT NULL)"""
WAKE_TARGETS = """CREATE TABLE IF NOT EXISTS full_suite_wake_targets (
    id TEXT PRIMARY KEY, terminal TEXT NOT NULL)"""
CREATE_SLOTS = """CREATE TABLE IF NOT EXISTS full_suite_create_slots (
    id TEXT NOT NULL, step TEXT NOT NULL, identity TEXT, PRIMARY KEY (id, step))"""
CREATES = """CREATE TABLE IF NOT EXISTS full_suite_creates (
    day INTEGER NOT NULL, identity TEXT NOT NULL, PRIMARY KEY (day, identity))"""


def _pending(connection):
    row = connection.execute("SELECT id, sha, started_at, deadline FROM full_suite_pending").fetchone()
    return dict(row) if row else None


def _last_sha(connection):
    row = connection.execute("SELECT sha FROM full_suite_runs ORDER BY rowid DESC LIMIT 1").fetchone()
    return row["sha"] if row else None


def runner_state(path, *, now=None):
    with _database(path) as connection:
        connection.execute("BEGIN")
        state = {"pending": _pending(connection), "last_sha": _last_sha(connection)}
        if state["pending"] and (row := _confirmation(connection, state["pending"]["id"])):
            entries = json.loads(row["comparison"])["newly_red"]
            state["confirmation"] = {
                "deadline": row["deadline"], "paths": [entry["path"] for entry in entries],
                "green_shas": sorted({entry["last_green_sha"] for entry in entries if entry["last_green_sha"]}),
            }
        rows = connection.execute("SELECT DISTINCT issue FROM full_suite_bugs "
                                  "WHERE issue IS NOT NULL AND stage != 'created' ORDER BY issue").fetchall()
        if rows:
            state["tickets"] = [row["issue"] for row in rows]
        day = int((time() if now is None else now) // 86400)
        trip = connection.execute("SELECT reason FROM full_suite_trips WHERE active = 1 AND (day IS NULL OR day = ?)",
                                  (day,)).fetchone()
        if trip:
            state["breaker"] = dict(trip)
        return state


def reserve_run(path, run):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _pending(connection) is None and _last_sha(connection) != run["sha"]:
            connection.execute("INSERT INTO full_suite_pending VALUES (1, ?, ?, ?, ?)",
                               [run[key] for key in ("id", "sha", "started_at", "deadline")])
        return _pending(connection)


def _confirmation(connection, ident):
    return connection.execute("SELECT * FROM full_suite_confirmation WHERE id = ?", (ident,)).fetchone()


def record_page(path, ident, page, data, *, confirmation=False):
    with _database(path) as connection:
        cursor = connection.execute(
            "INSERT INTO full_suite_pages SELECT ?, ?, ? FROM full_suite_pending WHERE id = ? "
            "AND EXISTS (SELECT 1 FROM full_suite_confirmation WHERE id = ?) = ? "
            "ON CONFLICT (id, page) DO UPDATE SET data = excluded.data",
            (_page_id(ident, confirmation), page, data, ident, ident, confirmation))
        return bool(cursor.rowcount)


def _page_id(ident, confirmation):
    return f"{ident}-confirm" if confirmation else ident


def _read_pages(connection, ident, pages):
    rows = connection.execute("SELECT page, data FROM full_suite_pages WHERE id = ? AND page <= ? ORDER BY page",
                              (ident, pages)).fetchall()
    if len(rows) != pages or rows[0]["page"] != 1:
        raise ValueError("Run is missing red evidence pages")
    return json.loads(b"".join(row["data"] for row in rows))


def _matches(connection, run):
    pending = _pending(connection)
    return pending is not None and all(pending[key] == run[key] for key in ("id", "sha", "started_at"))


def _already_recorded(connection, ident):
    return connection.execute("SELECT 1 FROM full_suite_runs WHERE id = ?", (ident,)).fetchone() is not None


def record_run(path, run, *, pages=None, require_pending=False):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if require_pending and not _matches(connection, run):
            return [] if _already_recorded(connection, run["id"]) else None
        if _confirmation(connection, run["id"]) is not None:
            return None
        if pages is not None:
            red = _read_pages(connection, run["id"], pages)
            if not valid_red(red):
                raise ValueError("Invalid red evidence")
            run = run | {"red": red}
        if run["outcome"] != "not run" and not _already_recorded(connection, run["id"]):
            _remember_base(connection, run["sha"], (row["path"] for row in run["red"]))
        return _save_run(connection, run)


def record_report(path, run, *, pages, confirm_deadline, confirmation):
    ident = run["id"]
    page_id = _page_id(ident, confirmation)
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not _matches(connection, run):
            return ("recorded", []) if _already_recorded(connection, ident) else (None, [])
        staged = _confirmation(connection, ident)
        if staged is not None and not confirmation:
            return "confirming", []
        if staged is None and confirmation:
            return None, []
        report = _read_pages(connection, page_id, pages)
        if not _valid_report(report, run["outcome"], confirmation):
            raise ValueError("Invalid full-suite file report")
        connection.execute("DELETE FROM full_suite_pages WHERE id = ?", (page_id,))
        if confirmation:
            initial = json.loads(staged["run"])
            comparison = json.loads(staged["comparison"])
            passed = initial.pop("passed", None)
            observed = _results(passed or (), initial["red"])
            requested = {entry["path"] for entry in comparison["newly_red"]}
            problem = None
            if run["outcome"] == "not run":
                problem = "the full-suite confirmation could not run; see the run results"
            elif any(path not in observed or observed[path] != result
                     for path, result in _results(report["passed"], report["red"]).items()
                     if path not in requested and (passed is not None or path in observed)):
                problem = "results on the same SHA disagree outside the requested rerun files"
            _settle(comparison, report, run)
            comparison["confirmation_log"] = run["log"]
            green = [entry["path"] for entry in comparison["newly_red"] if entry["status"] == "flaky"]
            initial["duration"] += run["duration"]
            return "recorded", _save_report(connection, initial, comparison, None if passed is None else observed,
                                            (passed or []) + green, problem)
        run = run | {"red": report["red"]}
        if run["outcome"] == "not run":
            problem = "the full suite could not run; see the run results"
            if (run["reason"] or "").startswith("the runner host is unreachable"):
                problem = "the full suite could not run because the runner host is unreachable"
            return "recorded", _save_report(connection, run, None, None, (), problem)
        comparison = _compare(connection, run, report["passed"])
        if comparison["newly_red"]:
            connection.execute("INSERT INTO full_suite_confirmation VALUES (?, ?, ?, ?)",
                               (ident, json.dumps(run | {"passed": report["passed"]}), json.dumps(comparison), confirm_deadline))
            return "confirming", []
        return "recorded", _save_report(connection, run, comparison, _results(report["passed"], run["red"]),
                                        report["passed"])


def _results(passed, red):
    return dict.fromkeys(passed) | {row["path"]: row["error"] for row in red}


def _save_report(connection, run, comparison, results, passed, problem=None):
    digest = sha256(json.dumps(results, sort_keys=True).encode()).hexdigest() if results is not None else None
    if digest and connection.execute(
        "SELECT 1 FROM full_suite_evidence e JOIN full_suite_runs r ON e.id = r.id "
        "WHERE r.sha = ? AND e.digest != ? AND e.problem IS NULL LIMIT 1", (run["sha"], digest)
    ).fetchone():
        problem = problem or "completed full-suite results on the same SHA disagree"
    connection.execute("INSERT INTO full_suite_evidence VALUES (?, ?, ?)", (run["id"], digest, problem))
    connection.execute("INSERT INTO full_suite_outbox (id, sha, comparison) VALUES (?, ?, ?)",
                       (run["id"], run["sha"], json.dumps(comparison)))
    if passed and not problem:
        connection.execute("INSERT INTO full_suite_admission_green VALUES (?, ?)", (run["id"], json.dumps(passed)))
    return _save_run(connection, run, comparison)


def _remember_green(connection, sha, paths):
    connection.executemany("INSERT INTO full_suite_green VALUES (?, ?) ON CONFLICT (path) DO UPDATE SET "
                           "sha = excluded.sha", ((path, sha) for path in paths))


def _compare(connection, run, passed):
    base = connection.execute("SELECT sha, red_paths FROM full_suite_base").fetchone()
    sha, previous = (base["sha"], set(json.loads(base["red_paths"]))) if base else (None, set())
    diff = {"base_sha": sha, "newly_red": [], "still_red": [],
            "newly_green": sorted(previous.intersection(passed))}
    for red in sorted(run["red"], key=lambda row: row["path"]):
        if red["path"] in previous:
            diff["still_red"].append(red)
        else:
            last = connection.execute("SELECT sha FROM full_suite_green WHERE path = ?", (red["path"],)).fetchone()
            diff["newly_red"].append(red | {"first_red_sha": run["sha"], "last_green_sha": last["sha"] if last else None})
    return diff


def _remember_base(connection, sha, paths):
    connection.execute("INSERT OR REPLACE INTO full_suite_base VALUES (1, ?, ?)", (sha, json.dumps(sorted(paths))))


def _settled_red(comparison):
    return ({row["path"] for row in comparison["still_red"]}
            | {row["path"] for row in comparison["newly_red"] if row["status"] == "confirmed"})


def _settle(comparison, report, run):
    failed = {row["path"]: row["error"] for row in report["red"]}
    passed = set(report["passed"])
    for entry in comparison["newly_red"]:
        path = entry["path"]
        if path in failed:
            status, rerun = "confirmed", {"status": "fail", "error": failed[path]}
        elif path in passed:
            status, rerun = "flaky", {"status": "pass", "error": None}
        else:
            status = "unconfirmed"
            rerun = {"status": "not run", "error": run["reason"] or "the rerun did not report this file"}
        entry.update(status=status, rerun=rerun, merges=report["merges"].get(entry["last_green_sha"]))


def _save_run(connection, run, comparison=None):
    ident = run["id"]
    row = run | {"red": json.dumps(run["red"])}
    connection.execute(f"INSERT OR IGNORE INTO full_suite_runs ({', '.join(FIELDS)}) VALUES "
                       f"({', '.join('?' * len(FIELDS))})", [row[field] for field in FIELDS])
    if comparison is not None:
        connection.execute("INSERT INTO full_suite_comparisons VALUES (?, ?)", (ident, json.dumps(comparison)))
    connection.execute("DELETE FROM full_suite_pages WHERE id IN (?, ?)", (ident, _page_id(ident, True)))
    connection.execute("DELETE FROM full_suite_confirmation WHERE id = ?", (ident,))
    connection.execute("DELETE FROM full_suite_pending WHERE id = ?", (ident,))
    old = connection.execute("SELECT r.id, r.log, c.comparison FROM full_suite_runs r "
                             "LEFT JOIN full_suite_comparisons c ON r.id = c.id ORDER BY r.rowid DESC "
                             "LIMIT -1 OFFSET ?", (KEPT,)).fetchall()
    held = {row[0] for row in connection.execute("SELECT id FROM full_suite_outbox "
                                                 "UNION SELECT origin FROM full_suite_bugs")}
    old = [row for row in old if row["id"] not in held]
    expired = {row["id"] for row in old}
    for table in ("full_suite_comparisons", "full_suite_evidence"):
        connection.executemany(f"DELETE FROM {table} WHERE id = ?", [(ident,) for ident in expired])
    connection.executemany("DELETE FROM full_suite_runs WHERE id = ?", [(ident,) for ident in expired])
    return [log for row in old for log in (row["log"], _confirmation_log(row["comparison"])) if log]


def _confirmation_log(comparison):
    return json.loads(comparison).get("confirmation_log") if comparison else None


def list_runs(path):
    with _database(path) as connection:
        rows = connection.execute("SELECT r.*, c.comparison FROM full_suite_runs r LEFT JOIN full_suite_comparisons c "
                                  "ON r.id = c.id ORDER BY r.rowid DESC").fetchall()
    return [dict(row) | {"red": json.loads(row["red"]), "comparison": json.loads(row["comparison"] or "null")}
            for row in rows]


def unfiled_runs(path):
    with _database(path) as connection:
        rows = connection.execute(
            "SELECT o.id, o.sha, o.comparison, o.position, e.problem FROM full_suite_outbox o "
            "LEFT JOIN full_suite_evidence e ON o.id = e.id ORDER BY o.position").fetchall()
    return [dict(row) | {"comparison": json.loads(row["comparison"])} for row in rows]


def filed_steps(path, ident):
    with _database(path) as connection:
        rows = connection.execute("SELECT step FROM full_suite_filed WHERE id = ?", (ident,)).fetchall()
    return {row["step"] for row in rows}


def mark_filed(path, ident, step):
    with _database(path) as connection:
        connection.execute("INSERT OR IGNORE INTO full_suite_filed VALUES (?, ?)", (ident, step))
        connection.execute("DELETE FROM full_suite_create_slots WHERE id = ? AND step = ?", (ident, step))


def finish_filing(path, ident):
    with _database(path) as connection:
        connection.execute("UPDATE full_suite_trips SET active = 0 WHERE id = ?", (ident,))
        for table in ("full_suite_outbox", "full_suite_filed", "full_suite_create_slots"):
            connection.execute(f"DELETE FROM {table} WHERE id = ?", (ident,))


def bug_tickets(path):
    with _database(path) as connection:
        return [dict(row) for row in connection.execute("SELECT * FROM full_suite_bugs ORDER BY issue, path")]


def save_bug(path, issue, keys, *, stage, origin, identity):
    with _database(path) as connection:
        connection.executemany("INSERT OR REPLACE INTO full_suite_bugs VALUES (?, ?, ?, ?, ?, ?)",
                               [(key, name, issue, stage, origin, identity) for key, name in keys])


def forget_bug(path, issue):
    with _database(path) as connection:
        connection.execute("DELETE FROM full_suite_bugs WHERE issue = ?", (issue,))


def forget_intent(path, keys):
    with _database(path) as connection:
        connection.executemany("DELETE FROM full_suite_bugs WHERE key = ? AND issue IS NULL",
                               [(key,) for key, _ in keys])


def valid_red(red):
    return isinstance(red, list) and all(
        isinstance(row, dict) and row.keys() == {"path", "error"}
        and all(isinstance(value, str) for value in row.values()) for row in red)


def _valid_report(report, outcome, confirmation):
    keys = {"red", "passed", "merges"} if confirmation else {"red", "passed"}
    if not isinstance(report, dict) or report.keys() != keys:
        return False
    red, passed = report["red"], report["passed"]
    if (not valid_red(red) or not isinstance(passed, list)
            or not all(isinstance(path, str) and path.strip() for path in passed)
            or bool(red) != (outcome == "fail") or outcome == "not run" and passed):
        return False
    paths = [row["path"] for row in red] + passed
    if not all(path.strip() for path in paths) or len(set(paths)) != len(paths):
        return False
    if not confirmation:
        return True
    merges = report["merges"]
    return isinstance(merges, dict) and all(
        _sha(base) and (shas is None or isinstance(shas, list) and all(_sha(sha) for sha in shas))
        for base, shas in merges.items()
    )


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


class _database:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        try:
            self.connection = sqlite3.connect(self.path)
            self.connection.row_factory = sqlite3.Row
            with self.connection:
                for schema in (SCHEMA, PENDING, PAGES, CONFIRMATION, COMPARISONS, GREEN, BASE,
                               OUTBOX, FILED, BUGS, EVIDENCE, TRIPS, ADMISSION, CREATES, ADMISSION_GREEN, WAKE_TARGETS,
                               CREATE_SLOTS):
                    self.connection.execute(schema)
        except sqlite3.Error as error:
            raise StoreError(f"Project database error: {error}") from error
        return self.connection.__enter__()

    def __exit__(self, kind, error, trace):
        with closing(self.connection):
            self.connection.__exit__(kind, error, trace)
        if isinstance(error, sqlite3.Error):
            raise StoreError(f"Project database error: {error}") from error
