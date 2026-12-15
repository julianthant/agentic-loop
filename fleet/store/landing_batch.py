import json
import sqlite3
from contextlib import closing

from .authors import COMMIT, NOW
from .database import connect
from .errors import StoreError

BATCH_SCHEMA = """CREATE TABLE IF NOT EXISTS landing_batches (
    generation INTEGER PRIMARY KEY, request TEXT UNIQUE NOT NULL,
    snapshot TEXT NOT NULL, progress TEXT NOT NULL)"""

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


class LandingBatches:
    def landing_batch(self, generation=None):
        if generation is None:
            return unpack(self._connection.execute(ACTIVE).fetchone())
        return unpack(self._connection.execute(
            "SELECT * FROM landing_batches WHERE generation = ?", (generation,)).fetchone())

    def start_batch(self, repository, base, members, request, workflow=None):
        if (not isinstance(repository, str) or not repository.strip() or not isinstance(request, str)
                or not request.strip() or not isinstance(base, str) or not COMMIT.fullmatch(base)
                or not isinstance(members, list) or not members):
            raise ValueError("expected repository, base SHA, ordered members and cut request")
        seen = set()
        for member in members:
            if (not isinstance(member, dict) or type(member.get("issue")) is not int or member["issue"] <= 0
                    or member["issue"] in seen or not isinstance(member.get("head"), str)
                    or not COMMIT.fullmatch(member["head"])):
                raise ValueError("each member needs a distinct issue and pinned head")
            seen.add(member["issue"])
        snapshot = encode(dict(repository=repository, base=base, members=members, workflow=workflow))
        db = self._connection
        with self._transaction(immediate=True):
            prior = db.execute("SELECT generation, snapshot FROM landing_batches WHERE request = ?", (request,)).fetchone()
            if prior:
                active = self.landing_batch()
                if prior[1] == snapshot and active and active["generation"] == prior[0]:
                    return active
                return None
            if db.execute("SELECT 1 FROM landing_slot WHERE held = 1").fetchone():
                return None
            progress = dict(revision=0, stage="reserved", attempt=0, operation=None, branch=None,
                            built_head=None, pull=None, run=None, checks={}, receipts={}, pending_halves=[], blockers=[])
            generation = db.execute("INSERT INTO landing_batches(request, snapshot, progress) VALUES (?, ?, ?)",
                                    (request, snapshot, encode(progress))).lastrowid
            db.execute("INSERT INTO landing_slot(repository, issue, ready_at, held, held_at) "
                       f"VALUES ('', ?, {NOW}, 1, {NOW})", (-generation,))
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
            if self.landing_batch() != current or len(states) != len(current["members"]):
                return None
            for state, member in zip(states, current["members"]):
                if (state.key != (current["repository"], member["issue"]) or state.head_sha != member["head"]
                        or not self.owns_member(state, member.get("pull"))):
                    return None
            return self.update_batch(current, **changes)

    def finish_batch(self, current):
        with self._transaction(immediate=True):
            if not current or self.landing_batch() != current:
                return False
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
            owner = db.execute("SELECT repository, issue FROM landing_slot WHERE held = 1").fetchone()
            if owner is None:
                return view
            repo, issue = owner
            if repo:
                return dict(view, stage="serial", repository=repo, members=[{"issue": issue}])
            if "landing_batches" in tables:
                batch = unpack(db.execute(ACTIVE).fetchone())
                if batch:
                    return batch
            return dict(view, stage="interrupted", generation=-issue, blockers=["missing batch record"])
    except (sqlite3.Error, ValueError, OSError) as error:
        raise StoreError(f"Cannot read landing status: {error}") from error
