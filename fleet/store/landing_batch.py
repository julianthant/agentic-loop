import json
import sqlite3
from contextlib import closing

from .authors import COMMIT, NOW
from .database import connect
from .errors import StoreError
from .landing_mode import read_mode, undrained

BATCH_SCHEMA = """CREATE TABLE IF NOT EXISTS landing_batches (
    generation INTEGER PRIMARY KEY, request TEXT UNIQUE NOT NULL,
    snapshot TEXT NOT NULL, progress TEXT NOT NULL)"""

RESOLUTION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS batch_resolutions (repository TEXT NOT NULL, issue INTEGER NOT NULL,
        base TEXT NOT NULL, head TEXT NOT NULL, PRIMARY KEY (repository, issue))""",
    """CREATE TRIGGER IF NOT EXISTS batch_resolution_leave AFTER UPDATE OF state ON tickets
    WHEN NEW.state NOT IN ('coding', 'landing', 'landing_check', 'landing_retry')
        OR NEW.state = 'landing_retry' AND OLD.state != 'coding'
    BEGIN DELETE FROM batch_resolutions WHERE repository = NEW.repository AND issue = NEW.issue; END""",
    """CREATE TRIGGER IF NOT EXISTS batch_resolution_replace AFTER INSERT ON tickets
    WHEN NEW.state NOT IN ('coding', 'landing_check')
    BEGIN DELETE FROM batch_resolutions WHERE repository = NEW.repository AND issue = NEW.issue; END""",
    """CREATE TRIGGER IF NOT EXISTS batch_resolution_forget AFTER DELETE ON tickets
    BEGIN DELETE FROM batch_resolutions WHERE repository = OLD.repository AND issue = OLD.issue; END""",
)

ACTIVE = """SELECT b.* FROM landing_batches b JOIN landing_slot s
            ON s.repository = '' AND s.issue = -b.generation AND s.held = 1"""
FIELDS = {"stage", "attempt", "operation", "branch", "built_head", "pull", "checks",
          "run", "receipts", "pending_halves", "blockers"}


def unpack(row):
    if row is not None:
        generation, request, snapshot, progress = row
        return dict(generation=generation, request=request, **json.loads(snapshot), **json.loads(progress))


def encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True)


def saved_pulls(db, generation, repo=None):
    return [dict(json.loads(pin), ready_at=at) for pin, at in db.execute(
        "SELECT pin, ready_at FROM batch_pulls WHERE generation IS ? AND (? IS NULL OR repository = ?) "
        "AND ready_at IS NOT NULL ORDER BY ready_at, rowid", (generation, repo, repo))]


def returned_pulls(db):
    rows = db.execute("SELECT p.pin, b.progress FROM batch_pulls p JOIN landing_batches b ON b.generation = p.generation "
                      "WHERE p.generation NOT IN (SELECT -issue FROM landing_slot WHERE repository = '' AND held = 1) "
                      "ORDER BY p.generation, p.rowid")
    pulls = [(json.loads(pin), json.loads(progress)["receipts"].get("operator_failures", {})) for pin, progress in rows]
    return [pin for pin, failed in pulls if failed.get(str(pin["pull"])) == pin["head"]]


class LandingBatches:
    def landing_batch(self, generation=None):
        if generation is None:
            return unpack(self._connection.execute(ACTIVE).fetchone())
        return unpack(self._connection.execute(
            "SELECT * FROM landing_batches WHERE generation = ?", (generation,)).fetchone())

    def unowned_pull(self, member):
        return not self._connection.execute(
            "SELECT 1 FROM owned WHERE (kind = 'pr' AND identity = ?) "
            "OR (kind IN ('local_branch', 'remote_branch') AND identity = ?) "
            "UNION ALL SELECT 1 FROM tickets WHERE branch = ? OR head_sha = ?",
            (str(member["pull"]), member["branch"], member["branch"], member["head"])).fetchone()

    def adopt_pull(self, pin, *, disarm):
        """Reserve the write once. Only a confirmed readback makes the pin selectable."""
        db = self._connection
        key = pin["repository"], pin["pull"]
        with self._transaction(immediate=True):
            if self.landing_batch() or not self.unowned_pull(pin):
                return False
            row = db.execute("SELECT pin, ready_at, generation FROM batch_pulls "
                             "WHERE repository = ? AND pull = ?", key).fetchone()
            if row and row[1] is None and disarm and json.loads(row[0])["head"] == pin["head"]:
                return False
            if row and not disarm and row[0] == encode(pin) and row[1] is not None and row[2] is None:
                return True
            db.execute("INSERT INTO batch_pulls(repository, pull, pin, ready_at) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT(repository, pull) DO UPDATE SET pin = excluded.pin, "
                       "ready_at = excluded.ready_at, generation = NULL",
                       (*key, encode(pin), None if disarm else self._clock()))
            return True

    def batch_pulls(self, repo, generation=None):
        return saved_pulls(self._connection, generation, repo)

    def start_batch(self, repository, base, members, request, workflow=None, *, mode=None):
        if (not isinstance(repository, str) or not repository.strip() or not isinstance(request, str)
                or not request.strip() or not isinstance(base, str) or not COMMIT.fullmatch(base)
                or not isinstance(members, list) or not members):
            raise ValueError("expected repository, base SHA, ordered members and cut request")
        seen = set()
        for member in members:
            if not isinstance(member, dict) or "issue" not in member:
                raise ValueError("expected a batch member")
            key = "issue" if member["issue"] is not None else "pull"
            number = member.get(key)
            if (type(number) is not int or number <= 0 or (key, number) in seen
                    or not isinstance(member.get("head"), str) or not COMMIT.fullmatch(member["head"])):
                raise ValueError("each member needs a distinct identity and pinned head")
            seen.add((key, number))
        snapshot = encode(dict(repository=repository, base=base, members=members, workflow=workflow))
        db = self._connection
        with self._transaction(immediate=True):
            prior = db.execute("SELECT generation, snapshot FROM landing_batches WHERE request = ?", (request,)).fetchone()
            if prior:
                active = self.landing_batch()
                if prior[1] == snapshot and active and active["generation"] == prior[0]:
                    return active
                return None
            if mode is not None and not self.cut_allowed(repository, mode):
                return None
            if db.execute("SELECT 1 FROM landing_slot WHERE held = 1").fetchone():
                return None
            if len({m["head"] for m in members}) != len(members):
                return None
            added = [m for m in members if m["issue"] is None]
            if added:
                queued = self.batch_pulls(repository)
                if (added != [m for m in queued if m in added] or any(not self.unowned_pull(m) for m in added)
                        or len({m.get("pull") for m in members}) != len(members)
                        or members != sorted(members, key=lambda m: m["ready_at"])):
                    return None
            progress = dict(revision=0, stage="reserved", attempt=0, operation=None, branch=None,
                            built_head=None, pull=None, run=None, checks={}, receipts={}, pending_halves=[], blockers=[])
            generation = db.execute("INSERT INTO landing_batches(request, snapshot, progress) VALUES (?, ?, ?)",
                                    (request, snapshot, encode(progress))).lastrowid
            db.executemany("UPDATE batch_pulls SET generation = ? WHERE repository = ? AND pull = ?",
                           [(generation, repository, m["pull"]) for m in added])
            db.execute("INSERT INTO landing_slot(repository, issue, ready_at, held, held_at) "
                       f"VALUES ('', ?, {NOW}, 1, {NOW})", (-generation,))
            if mode is not None and mode["cutover"]:
                self.change_landing_mode(mode, repository, idle=False, cutover=mode["cutover"] | {"generation": generation})
            return self.landing_batch()

    def update_batch(self, current, **changes):
        if not changes or changes.keys() - FIELDS:
            raise ValueError("only landing progress may change")
        with self._transaction(immediate=True):
            active = self.landing_batch()
            if not active or active != current:
                return None
            progress = {key: active[key] for key in FIELDS}
            progress.update(changes, revision=active["revision"] + 1)
            if (type(progress["attempt"]) is not int or progress["attempt"] < active["attempt"]
                    or not isinstance(progress["stage"], str) or not progress["stage"].strip()):
                raise ValueError("expected a stage and nondecreasing attempt")
            head = progress["built_head"]
            if head is not None and (not isinstance(head, str) or not COMMIT.fullmatch(head)):
                raise ValueError("expected a built head SHA")
            self._connection.execute("UPDATE landing_batches SET progress = ? WHERE generation = ?",
                                     (encode(progress), active["generation"]))
            return self.landing_batch()

    def owns_member(self, state, pull):
        if not self.match_unleased_round(state) or self.pending_control(state.issue):
            return False
        rows = self._connection.execute(
            "SELECT issue, kind FROM owned WHERE (kind = 'pr' AND identity = ?) "
            "OR (kind = 'remote_branch' AND identity = ?)", (str(pull), state.branch))
        return set(map(tuple, rows)) == {(state.issue, "pr"), (state.issue, "remote_branch")}

    def guard_batch(self, current, states, **changes):
        with self._transaction(immediate=True):
            if self.landing_batch() != current:
                return None
            tickets = [m for m in current["members"] if m["issue"] is not None]
            added = [m for m in current["members"] if m["issue"] is None]
            if (len(states) != len(tickets) or added != self.batch_pulls(current["repository"], current["generation"])
                    or any(not self.unowned_pull(m) for m in added)):
                return None
            for state, member in zip(states, tickets):
                if (state.key != (current["repository"], member["issue"]) or state.head_sha != member["head"]
                        or state.branch != member.get("branch", state.branch)
                        or state.updated_at != member.get("ready_at", state.updated_at)
                        or not self.owns_member(state, member.get("pull"))):
                    return None
            return self.update_batch(current, **changes)

    def split_batch(self, current, states, *, conflicts, notes, failures, request):
        with self._transaction(immediate=True):
            found = {"conflicts": current["receipts"].get("conflicts", []) + conflicts}
            if failures:
                found["operator_failures"] = current["receipts"].get("operator_failures", {}) | failures
            removed = {row["head"] for row in conflicts}
            clean = [member for member in current["members"] if member["head"] not in removed]
            pending = current["pending_halves"]
            waiting = pending and not clean
            closed = self.guard_batch(current, states, stage="returned" if waiting else "split", blockers=[],
                                      receipts=current["receipts"] | found)
            if not closed or not waiting and not self.finish_batch(closed):
                return False
            for state in states:
                if state.issue in notes:
                    self.enter_landing(state, "landing_retry", base=current["base"], notes=notes[state.issue])
                    self._connection.execute("INSERT INTO batch_resolutions VALUES (?, ?, ?, ?)",
                                             (*state.key, current["base"], state.head_sha))
            if clean:
                batch = self.start_batch(current["repository"], current["base"], clean, request, current["workflow"])
                self.update_batch(batch, receipts=found, pending_halves=pending)
            return True

    def batch_conflicts(self, repo, member):
        return [json.loads(row[0]) for row in self._connection.execute(
            "SELECT c.value FROM landing_batches b, json_each(b.progress, '$.receipts.conflicts') c "
            "WHERE json_extract(b.snapshot, '$.repository') = ? "
            "AND json_extract(c.value, '$.against') = 'member' AND json_extract(c.value, '$.head') = ? "
            "AND json_extract(c.value, '$.pull') = ? ORDER BY b.generation", (repo, member["head"], member["pull"]))]

    def batch_returned(self, state):
        return bool(self._connection.execute(
            "SELECT 1 FROM batch_resolutions WHERE repository = ? AND issue = ? AND base = ? AND head = ?",
            (*state.key, state.landing_base, state.reviewed_sha)).fetchone())

    def rebuild_batch(self, current, base, request):
        with self._transaction(immediate=True):
            if current["operation"] or not self.finish_batch(current, record_cleanup=True):
                return
            self._succeed(current, base, current["members"], current["pending_halves"], request)

    def _succeed(self, current, base, members, pending, request):
        batch = self.start_batch(current["repository"], base, members, request, current["workflow"])
        if not batch:
            raise StoreError("Could not reserve the next batch generation")
        if pending:
            self.update_batch(batch, pending_halves=pending)

    def halve_batch(self, current, states, *, halves, failure, request):
        with self._transaction(immediate=True):
            left, right = halves
            pending = [right, *current["pending_halves"]]
            closed = self.guard_batch(current, states, stage="split", blockers=[], pending_halves=[left, *pending],
                                      receipts=current["receipts"] | {"failure": failure})
            if not closed or not self.finish_batch(closed, record_cleanup=True):
                return False
            self._succeed(current, current["base"], left, pending, request)
            return True

    def next_half(self, current, base, members, pending, request):
        with self._transaction(immediate=True):
            if current["operation"] or not self.finish_batch(current, record_cleanup=True):
                return False
            if members:
                self._succeed(current, base, members, pending, request)
            return True

    def return_member(self, current, states, *, failure, notes, evidence, blocked):
        """End the ticket's landing round once. Its saved halves stay with the batch."""
        with self._transaction(immediate=True):
            closed = self.guard_batch(current, states, stage="returned", blockers=[],
                                      receipts=current["receipts"] | {"failure": failure})
            if not closed:
                return False
            [state] = states
            self.enter_landing(state, "push", base=current["base"])
            if not self.settle_landing(self.ticket_round(*state.key), "landing_retry", notes=notes, failure=evidence,
                                       blocked=blocked):
                raise StoreError("Could not return the ticket to its landing coder")
            return True

    def batch_rerun(self, repo, head):
        return bool(self._connection.execute(
            "SELECT 1 FROM landing_batches WHERE json_extract(snapshot, '$.repository') = ? "
            "AND json_extract(progress, '$.receipts.rerun.head') = ?", (repo, head)).fetchone())

    def finish_batch(self, current, *, record_cleanup=False):
        with self._transaction(immediate=True):
            if not current or self.landing_batch() != current:
                return False
            if record_cleanup and current["branch"] and current["receipts"].get("push") == current["built_head"]:
                cleanup = {"branch": current["branch"], "head": current["built_head"]}
                if current["stage"] != "merged" and current["pull"]:
                    pull = current["pull"]
                    cleanup["pull"] = pull["number"] if isinstance(pull, dict) else pull
                self.update_batch(current, receipts=current["receipts"] | {"cleanup": cleanup})
            if current["stage"] != "merged":
                failed = current["receipts"].get("operator_failures", {})
                self._connection.executemany(
                    "UPDATE batch_pulls SET generation = NULL WHERE generation = ? AND pull = ?",
                    [(current["generation"], m["pull"]) for m in current["members"]
                     if m["issue"] is None and failed.get(str(m["pull"])) != m["head"]])
            self._connection.execute("DELETE FROM landing_slot WHERE repository = '' AND issue = ?",
                                     (-current["generation"],))
            return True


def landing_status(path):
    view = dict(generation=None, stage="empty", members=[], blockers=[], run=None)
    try:
        if not path.exists():
            return view
        with closing(connect(path, read_only=True)) as db:
            db.execute("BEGIN")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "landing_slot" not in tables:
                return view
            if "landing_modes" in tables:
                for (repo,) in db.execute("SELECT repository FROM landing_modes").fetchall():
                    view["landing"] = {"repository": repo} | read_mode(db, repo)
                    view["undrained"] = undrained(db, repo, view["landing"]["mode"])
            if "batch_pulls" in tables:
                queued = saved_pulls(db, None)
                if queued:
                    view["queued"] = queued
                if "landing_batches" in tables and (returned := returned_pulls(db)):
                    view["returned"] = returned
            owner = db.execute("SELECT repository, issue FROM landing_slot WHERE held = 1").fetchone()
            if owner is None:
                return view
            repo, issue = owner
            if repo:
                return dict(view, stage="serial", repository=repo, members=[{"issue": issue}])
            if "landing_batches" in tables:
                batch = unpack(db.execute(ACTIVE).fetchone())
                if batch:
                    return view | batch
            return dict(view, stage="interrupted", generation=-issue, blockers=["missing batch record"])
    except (sqlite3.Error, ValueError, OSError) as error:
        raise StoreError(f"Cannot read landing status: {error}") from error
