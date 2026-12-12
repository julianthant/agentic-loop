import json
import tempfile
import unittest
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier
from time import perf_counter
from unittest.mock import patch

from fleet import store
from fleet.store import LeaseSession, open_project, read_seat_occupancy, seats
from fleet.store.accounts import AccountsStore, AccountKey, UsageReading
from fleet.store.runs import record_page, record_report, reserve_run
from tests.store.test_runs import run


class WriterProbe(unittest.TestCase):
    def test_writer_windows(self):
        samples = defaultdict(list)
        waits = defaultdict(list)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = [root / f"project-{n}.db" for n in range(3)]
        accounts = AccountsStore(root / "accounts.db")
        key = AccountKey("host", "agent", "seat")
        accounts.record_pass({key: UsageReading(1, ())}, now=1)
        accounts.reservations(seats.serve, paths)
        for path in paths:
            with open_project(path) as project:
                with project._connection as db:
                    db.executemany("INSERT INTO coder_sessions VALUES (?, ?, 'agent/model/medium', 1, NULL)",
                                   [(i, f"old-{i}") for i in range(100, 2100)])
                for i in range(1, 25):
                    session = LeaseSession(f"d{i}", f"p{i}", "host", "", "agent/model/medium", "normal")
                    project.open_lease(i, "coder", repository="team/project", stage="Coding", session=session)

        class Timed(store.sqlite3.Connection):
            started = None

            def execute(self, sql, *args):
                before = perf_counter()
                result = super().execute(sql, *args)
                if sql == "BEGIN IMMEDIATE":
                    self.started = perf_counter()
                    self.label = phase if self.account else ("project setup" if phase.startswith("seat") else phase)
                    waits[self.label].append((self.started - before) * 1000)
                return result

            def __exit__(self, *args):
                result = super().__exit__(*args)
                if self.started is not None:
                    samples[self.label].append((perf_counter() - self.started) * 1000)
                    self.started = None
                return result

        connect = store.sqlite3.connect

        def timed(path, **kwargs):
            db = connect(path, factory=Timed, **kwargs)
            db.account = path == accounts.path
            return db

        def writer_scan(path, configured):
            with open_project(path, accounts=configured) as project:
                leases = project.list_leases()
            db = store.connect(path, read_only=True)
            try:
                return leases, *seats.displaced(db)
            finally:
                db.close()

        with patch.object(store.sqlite3, "connect", timed), patch.object(store, "_initialized", {}):
            for i in range(7):
                phase = ["seat writer scan", "seat snapshot cold"][i] if i < 2 else "seat snapshot warm"
                request = f"request-{i}"
                with patch.object(store, "_seat_snapshot", store._seat_snapshot if i else writer_scan):
                    accounts.admit(request, {"checked_at": 1}, key, "agent/model/medium", now=1, base=request, issued=request,
                               occupancy=partial(read_seat_occupancy, None, 1, {}, 600), decide=lambda *_: None)

            phase = "report"
            for i in range(1, 6):
                record = run(i) | {"sha": f"{i:040x}"}
                phase = "reserve"
                reserve_run(paths[0], {k: record[k] for k in ("id", "sha", "started_at")} | {"deadline": 100})
                data = json.dumps({"passed": [f"tests/file-{j}" for j in range(5000)], "red": []}).encode()
                record_page(paths[0], record["id"], 1, data)
                phase = "report"
                self.assertEqual(record_report(paths[0], record, pages=1, confirm_deadline=100,
                                               confirmation=False)[0], "recorded")

            phase = "reopen"
            with open_project(paths[0]):
                pass

            def write(i):
                with open_project(paths[0]) as project:
                    barrier.wait()
                    owner = {"dispatch": f"d{i}", "terminal": f"p{i}"}
                    if phase == "lease":
                        project.update_lease(i, "coder", **owner, event={"kind": "prompt"})
                    else:
                        project.complete_round("team/project", i, **owner, branch=f"task/{i}",
                                               worktree=f"work/{i}", pushed=f"{i:040x}")

            with ThreadPoolExecutor(24) as pool:
                for phase in ("lease", "handoff"):
                    barrier = Barrier(24, timeout=30)
                    list(pool.map(write, range(1, 25)))
        for label, values in samples.items():
            print(f"WRITER {label} n={len(values)} max_hold_ms={max(values):.3f} max_wait_ms={max(waits[label]):.3f}")
