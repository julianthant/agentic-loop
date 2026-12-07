from contextlib import contextmanager
from os import getpid, kill

from .releases import Releases


QUESTIONS_SCHEMA = (
    "DROP TRIGGER IF EXISTS delete_lease_answer",
    "DROP TRIGGER IF EXISTS replace_lease_answer",
    "DROP TABLE IF EXISTS answers",
    """CREATE TABLE IF NOT EXISTS questions (
        id TEXT PRIMARY KEY,
        issue INTEGER NOT NULL,
        role TEXT NOT NULL,
        dispatch TEXT NOT NULL,
        answer TEXT,
        launch TEXT,
        asked_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS question_launches (
        launch TEXT PRIMARY KEY,
        dispatch TEXT
    )""",
    "DROP TABLE IF EXISTS question_wakes",
    """CREATE TABLE IF NOT EXISTS question_claims (
        dispatch TEXT PRIMARY KEY,
        terminal TEXT NOT NULL,
        pid INTEGER NOT NULL,
        token TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS closed_questions (id TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS question_deliveries (id TEXT PRIMARY KEY, dispatch TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS question_seats (
        issue INTEGER NOT NULL, role TEXT NOT NULL, dispatch TEXT NOT NULL, terminal TEXT NOT NULL,
        PRIMARY KEY (issue, role, dispatch)
    )""",
    """CREATE TRIGGER IF NOT EXISTS remember_question_seat AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN INSERT OR IGNORE INTO question_seats VALUES (OLD.issue, OLD.role, OLD.dispatch, OLD.terminal); END""",
    """CREATE TABLE IF NOT EXISTS release_fences (
        issue INTEGER NOT NULL,
        role TEXT NOT NULL,
        dispatch TEXT NOT NULL,
        terminal TEXT NOT NULL,
        pid INTEGER NOT NULL,
        PRIMARY KEY (issue, role)
    )""",
    """CREATE TABLE IF NOT EXISTS question_receipts (
        id TEXT PRIMARY KEY,
        terminal TEXT NOT NULL
    )""",
    """CREATE TRIGGER IF NOT EXISTS cancel_release_fences AFTER DELETE ON leases
    BEGIN
        DELETE FROM release_fences WHERE issue = OLD.issue AND role = OLD.role;
    END""",
    "DROP TRIGGER IF EXISTS cancel_question_holds",
    """CREATE TRIGGER IF NOT EXISTS cancel_lease_questions AFTER DELETE ON leases
    BEGIN
        DELETE FROM questions WHERE issue = OLD.issue AND role = OLD.role;
    END""",
    "DROP TRIGGER IF EXISTS take_launch_answers",
    """CREATE TRIGGER take_launch_answers AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN
        INSERT OR IGNORE INTO closed_questions SELECT id FROM questions WHERE issue = NEW.issue AND role = NEW.role
            AND launch IN (SELECT launch FROM question_launches WHERE dispatch = NEW.dispatch);
        DELETE FROM questions WHERE issue = NEW.issue AND role = NEW.role
            AND launch IN (SELECT launch FROM question_launches WHERE dispatch = NEW.dispatch);
    END""",
)

ASKER = "? IN (dispatch, terminal, 'dispatch:' || dispatch)"
OWNER = f"""SELECT issue, role, dispatch FROM (
    SELECT issue, role, dispatch, 0 AS rank FROM leases WHERE {ASKER}
    UNION ALL
    SELECT seat.issue, seat.role, seat.dispatch, 1 FROM prior_lease_seats AS seat JOIN leases
        ON leases.issue = seat.issue AND leases.role = seat.role
        WHERE ? IN (seat.dispatch, 'dispatch:' || seat.dispatch)
    UNION ALL
    SELECT seat.issue, seat.role, seat.dispatch, 1 FROM question_seats AS seat JOIN leases
        ON leases.issue = seat.issue AND leases.role = seat.role
        WHERE ? IN (seat.dispatch, seat.terminal, 'dispatch:' || seat.dispatch)
) ORDER BY rank, role != 'coder' LIMIT 1"""
LATE = """JOIN leases ON leases.issue = questions.issue AND leases.role = questions.role
    AND leases.dispatch != questions.dispatch AND questions.answer IS NOT NULL"""
PROVISIONAL = "ask:%"
PROVISIONAL_SECONDS = 10 * 60


class QuestionLeases(Releases):
    @contextmanager
    def question_admission(self):
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            yield

    def wake_in_progress(self, sender, mine=None):
        claim = self._connection.execute(
            "SELECT pid, token FROM question_claims WHERE ? IN (dispatch, terminal, 'dispatch:' || dispatch)",
            (sender,)).fetchone()
        if claim is None:
            return False
        if mine is not None and claim["pid"] == getpid():
            return claim["token"] in mine
        try:
            kill(claim["pid"], 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    def claim_wake(self, lease, token):
        self._connection.execute("INSERT OR REPLACE INTO question_claims VALUES (?, ?, ?, ?)",
                                 (lease.session.dispatch, lease.session.terminal, getpid(), token))

    def release_wake(self, token):
        with self._connection:
            self._connection.execute("DELETE FROM question_claims WHERE token = ?", (token,))

    def release_wakes(self, active):
        with self.question_admission():
            claimed = {row["token"] for row in self._connection.execute(
                "SELECT token FROM question_claims WHERE pid = ?", (getpid(),))}
            self._connection.executemany("DELETE FROM question_claims WHERE token = ?",
                                         ((token,) for token in claimed - set(active)))

    def open_question(self, question, sender, mine=None):
        with self.question_admission():
            if self.wake_in_progress(sender, mine):
                return None
            if self._connection.execute("SELECT 1 FROM closed_questions WHERE id = ?", (question,)).fetchone():
                return True
            owner = self._connection.execute(OWNER, (sender, sender, sender)).fetchone()
            if owner is None:
                return False
            self._connection.execute("INSERT OR IGNORE INTO questions (id, issue, role, dispatch, asked_at) "
                                     "VALUES (?, ?, ?, ?, ?)", (question, *owner, self._clock()))
            return True

    def rename_question(self, old, new):
        with self._connection:
            self._rename(old, new)

    def _rename(self, old, new):
        if self._connection.execute("SELECT 1 FROM questions WHERE id = ? UNION ALL "
                                    "SELECT 1 FROM closed_questions WHERE id = ?", (new, new)).fetchone():
            self._connection.execute("DELETE FROM questions WHERE id = ?", (old,))
        else:
            self._connection.execute("UPDATE questions SET id = ? WHERE id = ?", (new, old))
        self._connection.execute("DELETE FROM question_receipts WHERE id = ?", (old,))

    def drop_question(self, question):
        with self._connection:
            self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
            self._connection.execute("DELETE FROM question_receipts WHERE id = ?", (question,))

    def hold_answer(self, question, sender, answer):
        with self._connection:
            if self._connection.execute("SELECT 1 FROM closed_questions WHERE id = ?", (question,)).fetchone():
                return True
            if self._connection.execute("SELECT 1 FROM questions WHERE id = ?", (question,)).fetchone():
                self._connection.execute("UPDATE questions SET answer = COALESCE(answer, ?) WHERE id = ?",
                                         (answer, question))
                return True
            owner = self._connection.execute(OWNER, (sender, sender, sender)).fetchone()
            if owner is not None:
                self._connection.execute("INSERT INTO questions (id, issue, role, dispatch, answer, asked_at) "
                                         "VALUES (?, ?, ?, ?, ?, ?)", (question, *owner, answer, self._clock()))
            return owner is not None

    def question_delivered(self, question, sender):
        with self._connection:
            self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
            self._connection.execute("DELETE FROM question_deliveries WHERE id = ?", (question,))
            self._connection.execute("INSERT OR IGNORE INTO closed_questions VALUES (?)", (question,))
            return self._connection.execute(
                f"UPDATE leases SET updated_at = ?, prompted_at = NULL WHERE {ASKER}", (self._clock(), sender),
            ).rowcount

    def waiting_dispatches(self):
        return frozenset(row["dispatch"] for row in self._connection.execute(
            "SELECT dispatch FROM questions WHERE answer IS NULL AND (id NOT LIKE ? OR asked_at > ?)",
            (PROVISIONAL, self._clock() - PROVISIONAL_SECONDS)))

    def answered_leases(self):
        return frozenset((row["issue"], row["role"]) for row in self._connection.execute(
            """SELECT questions.issue, questions.role FROM questions JOIN leases
               ON leases.issue = questions.issue AND leases.role = questions.role
               AND leases.dispatch = questions.dispatch WHERE questions.answer IS NOT NULL"""))

    def late_answers(self):
        return [(row["id"], row["issue"], row["role"], row["answer"]) for row in self._connection.execute(
            """SELECT questions.id, questions.issue, questions.role, questions.answer FROM questions JOIN leases
               ON leases.issue = questions.issue AND leases.role = questions.role
               AND leases.dispatch != questions.dispatch
               WHERE questions.answer IS NOT NULL ORDER BY questions.asked_at, questions.id""")]

    def take_late(self, question):
        with self.question_admission():
            row = self._connection.execute(
                f"""SELECT leases.dispatch, leases.terminal, leases.host FROM questions {LATE}
                    WHERE questions.id = ? AND questions.launch IS NULL""", (question,)).fetchone()
            if row is not None:
                self._connection.execute("INSERT OR REPLACE INTO question_deliveries VALUES (?, ?)",
                                         (question, row["dispatch"]))
            return row and (row["dispatch"], row["terminal"], row["host"])

    def settle_late(self, question, dispatch):
        with self.question_admission():
            claimed = self._connection.execute(
                f"""SELECT questions.launch FROM questions {LATE} JOIN question_deliveries AS delivery
                    ON delivery.id = questions.id AND delivery.dispatch = leases.dispatch
                    WHERE questions.id = ? AND leases.dispatch = ?""", (question, dispatch)).fetchone()
            if claimed is None:
                return False
            self._connection.execute("DELETE FROM question_deliveries WHERE id = ?", (question,))
            if claimed["launch"] is None:
                self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
                self._connection.execute("INSERT OR IGNORE INTO closed_questions VALUES (?)", (question,))
                self._connection.execute("UPDATE leases SET updated_at = ?, prompted_at = NULL WHERE dispatch = ?",
                                         (self._clock(), dispatch))
            return True

    def seat_aliases(self):
        rows = self._connection.execute(
            """SELECT issue, role, dispatch, terminal FROM leases
               UNION SELECT seat.issue, seat.role, seat.dispatch, seat.terminal FROM question_seats AS seat
                   JOIN leases ON leases.issue = seat.issue AND leases.role = seat.role
               UNION SELECT seat.issue, seat.role, seat.dispatch, NULL FROM prior_lease_seats AS seat
                   JOIN leases ON leases.issue = seat.issue AND leases.role = seat.role""").fetchall()
        aliases = {}
        for row in rows:
            for name in (row["dispatch"], f"dispatch:{row['dispatch']}", row["terminal"]):
                if name:
                    aliases.setdefault(name, (row["issue"], row["role"]))
        return aliases

    def waiting_seats(self):
        return frozenset((row["issue"], row["role"]) for row in self._connection.execute(
            "SELECT issue, role FROM questions WHERE answer IS NULL AND (id NOT LIKE ? OR asked_at > ?)",
            (PROVISIONAL, self._clock() - PROVISIONAL_SECONDS)))

    def freeze_brief(self, lease, launch):
        with self._connection:
            if self._connection.execute("INSERT OR IGNORE INTO question_launches (launch) VALUES (?)",
                                        (launch,)).rowcount:
                self._connection.execute(
                    """UPDATE questions SET launch = ? WHERE issue = ? AND role = ? AND answer IS NOT NULL
                       AND (launch IS NULL OR launch != ?)""",
                    (launch, lease.issue, lease.role, launch))
            return [(row["id"], row["answer"]) for row in self._connection.execute(
                "SELECT id, answer FROM questions WHERE launch = ? ORDER BY asked_at, id", (launch,))]

    def bind_launch(self, launch, dispatch):
        with self._connection:
            self._connection.execute("UPDATE question_launches SET dispatch = ? WHERE launch = ?", (dispatch, launch))

    def _fenced(self, issue, role):
        fences = self._connection.execute(
            """SELECT fence.pid, fence.dispatch = leases.dispatch AND fence.terminal = leases.terminal AS current
               FROM release_fences AS fence LEFT JOIN leases ON leases.issue = fence.issue AND leases.role = fence.role
               WHERE fence.issue = ? AND fence.role = ?""", (issue, role)).fetchall()
        live = [fence for fence in fences if fence["current"] and _alive(fence["pid"])]
        if len(live) != len(fences):
            self._connection.execute("DELETE FROM release_fences WHERE issue = ? AND role = ? AND pid != ?",
                                     (issue, role, live[0]["pid"] if live else -1))
        return bool(live)

    def fence_release(self, lease, reason):
        with self.question_admission():
            current = self._connection.execute(
                "SELECT 1 FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?",
                (lease.issue, lease.role, lease.session.dispatch, lease.session.terminal)).fetchone()
            if current is None or reason is None or reason != "hold" and lease.issue in self.question_holds():
                return False
            self._fenced(lease.issue, lease.role)
            self._connection.execute("INSERT OR REPLACE INTO release_fences VALUES (?, ?, ?, ?, ?)",
                                     (lease.issue, lease.role, lease.session.dispatch, lease.session.terminal, getpid()))
            return True

    def unfence_release(self, lease):
        with self._connection:
            self._connection.execute("DELETE FROM release_fences WHERE issue = ? AND role = ? AND dispatch = ? AND pid = ?",
                                     (lease.issue, lease.role, lease.session.dispatch, getpid()))

    def open_owned_question(self, question, issue, role, *, dispatch, terminal):
        with self.question_admission():
            if not self._connection.execute(
                    "SELECT 1 FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?",
                    (issue, role, dispatch, terminal)).fetchone():
                return False
            existing = self._receipt(question)
            if existing is not None:
                return existing == (issue, role, dispatch, terminal)
            if self._connection.execute("SELECT 1 FROM questions WHERE id = ?", (question,)).fetchone():
                return False
            if self.wake_in_progress(dispatch):
                return None
            self._connection.execute("INSERT INTO questions (id, issue, role, dispatch, asked_at) VALUES (?, ?, ?, ?, ?)",
                                     (question, issue, role, dispatch, self._clock()))
            self._connection.execute("INSERT INTO question_receipts VALUES (?, ?)", (question, terminal))
            return True

    def finish_owned_question(self, question, issue, role, dispatch, terminal, sent):
        with self.question_admission():
            if self._receipt(question) != (issue, role, dispatch, terminal):
                return False
            if sent:
                self._rename(question, sent)
            else:
                self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
                self._connection.execute("DELETE FROM question_receipts WHERE id = ?", (question,))
            return True

    def _receipt(self, question):
        row = self._connection.execute(
            """SELECT questions.issue, questions.role, questions.dispatch, receipt.terminal FROM questions
               JOIN question_receipts AS receipt ON receipt.id = questions.id
               WHERE questions.id = ? AND questions.answer IS NULL""", (question,)).fetchone()
        return None if row is None else tuple(row)


def _alive(pid):
    if pid == getpid():
        return True
    try:
        kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


@contextmanager
def release_fence(database, lease, reason):
    from . import open_project

    with open_project(database) as store:
        admitted = store.fence_release(lease, reason)
    try:
        yield admitted
    finally:
        if admitted:
            with open_project(database) as store:
                store.unfence_release(lease)
