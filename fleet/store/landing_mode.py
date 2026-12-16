import json

from .errors import StoreError

GATE_ROUND = "Gate round: "
MODE_SCHEMA = "CREATE TABLE IF NOT EXISTS landing_modes (repository TEXT PRIMARY KEY, record TEXT NOT NULL)"
SERIAL = {"revision": 0, "mode": "serial", "phase": "steady", "settings": {}, "cutover": None, "at": None}


def read_mode(db, repo):
    row = db.execute("SELECT record FROM landing_modes WHERE repository = ?", (repo,)).fetchone()
    return complete(repo, row[0]) if row else dict(SERIAL)


def switched(record):
    return record["mode"] == "batch" or record["phase"] != "steady"


def complete(repo, text):
    try:
        record = json.loads(text)
    except ValueError:
        record = None
    if not isinstance(record, dict) or not SERIAL.keys() <= record.keys() or not isinstance(record["settings"], dict):
        raise StoreError(f"the saved landing mode of {repo} is corrupt")
    return record


def saved_landing(db):
    rows = [{"repository": repo} | complete(repo, text) for repo, text in db.execute(
        "SELECT repository, record FROM landing_modes ORDER BY repository")]
    batches = [row for row in rows if row["mode"] == "batch"]
    aliases = {row["repository"].casefold() for row in batches}
    active = batches + [row for row in rows if row["mode"] != "batch" and switched(row)
                        and row["repository"].casefold() not in aliases]
    if len(active) > 1:
        raise StoreError("more than one saved landing mode is active: " + ", ".join(row["repository"] for row in active))
    return next(iter(active or rows), None)


def undrained(db, repo, mode):
    held = [(name, issue) for name, issue in db.execute("SELECT repository, issue FROM landing_slot WHERE held = 1")]
    work = [f"{name}#{issue} holds the landing slot" if name else f"batch generation {-issue} is active"
            for name, issue in held]
    if mode == "serial":
        work += [f"#{issue} is still landing" for (issue,) in db.execute(
            "SELECT issue FROM tickets WHERE repository = ? AND blocked IS NULL "
            "AND state IN ('landing', 'landing_check') ORDER BY issue", (repo,)) if (repo, issue) not in held]
    return work


class LandingModes:
    def landing_mode(self, repo):
        return read_mode(self._connection, repo)

    def undrained(self, repo):
        return undrained(self._connection, repo, self.landing_mode(repo)["mode"])

    def serial_landing(self, repo):
        return self.landing_mode(repo)["mode"] == "serial" and not self.landing_batch()

    def blocks_landing(self, state, project):
        mode, batch = self.landing_mode(state.repository), self.landing_batch()
        saved, revision = getattr(project, "landing", None), getattr(project, "landing_revision", None)
        if (mode["mode"] == "batch" and mode != saved or mode["mode"] == "serial" and saved
                or revision is not None and revision != mode["revision"]):
            return True
        if not batch or not saved:
            return bool(batch)
        return any(member["issue"] == state.issue for half in (batch["members"], *batch["pending_halves"]) for member in half)

    def change_landing_mode(self, current, repo, *, idle=True, **changes):
        with self._transaction(immediate=True):
            if self.landing_mode(repo) != current or idle and self.undrained(repo):
                return None
            record = current | changes | {"revision": current["revision"] + 1, "at": self._clock()}
            self._connection.execute("INSERT OR REPLACE INTO landing_modes VALUES (?, ?)", (repo, json.dumps(record)))
            if record["mode"] == "serial" and current["mode"] == "batch":
                self._retire_aliases(repo)
                self._connection.execute(
                    "UPDATE tickets SET landing_base = NULL WHERE repository = ? AND (state = 'landing' "
                    "OR state = 'landing_retry' AND substr(notes, 1, ?) = ? OR state = 'coding' AND source = 'gate')",
                    (repo, len(GATE_ROUND), GATE_ROUND))
            if record["mode"] == "batch":
                self._connection.execute("DELETE FROM landing_slot WHERE repository = ? AND held = 0", (repo,))
            return record

    def _retire_aliases(self, repo):
        rows = self._connection.execute("SELECT repository, record FROM landing_modes").fetchall()
        aliases = [name for name, text in rows if name != repo and name.casefold() == repo.casefold()
                   and complete(name, text)["mode"] == "serial"]
        self._connection.executemany("DELETE FROM landing_modes WHERE repository = ?", [(name,) for name in aliases])

    def cut_allowed(self, repo, mode):
        return (self.landing_mode(repo) == mode and mode["mode"] == "batch" and mode["phase"] != "draining"
                and not (mode["cutover"] or {}).get("generation"))
