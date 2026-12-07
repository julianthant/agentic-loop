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
    """CREATE TABLE IF NOT EXISTS question_holds (
        issue INTEGER PRIMARY KEY,
        role TEXT NOT NULL,
        question TEXT NOT NULL,
        dispatch TEXT NOT NULL,
        restored INTEGER NOT NULL DEFAULT 0,
        linked_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS release_fences (
        issue INTEGER NOT NULL,
        role TEXT NOT NULL,
        dispatch TEXT NOT NULL,
        PRIMARY KEY (issue, role)
    )""",
    """CREATE TRIGGER IF NOT EXISTS cancel_question_holds AFTER DELETE ON leases
    BEGIN
        DELETE FROM question_holds WHERE issue = OLD.issue AND role = OLD.role;
        DELETE FROM release_fences WHERE issue = OLD.issue AND role = OLD.role;
    END""",
    """CREATE TRIGGER IF NOT EXISTS cancel_lease_questions AFTER DELETE ON leases
    BEGIN
        DELETE FROM questions WHERE issue = OLD.issue AND role = OLD.role;
    END""",
    """CREATE TRIGGER IF NOT EXISTS take_launch_answers AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN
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
) ORDER BY rank, role != 'coder' LIMIT 1"""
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

    def release_wakes(self, mine):
        with self._connection:
            self._connection.execute(
                f"DELETE FROM question_claims WHERE pid = ? AND token NOT IN ({', '.join('?' * len(mine))})",
                (getpid(), *mine))

    def open_question(self, question, sender, mine=None):
        with self.question_admission():
            if self.wake_in_progress(sender, mine):
                return None
            owner = self._connection.execute(OWNER, (sender, sender)).fetchone()
            if owner is None:
                return False
            self._connection.execute("INSERT OR IGNORE INTO questions (id, issue, role, dispatch, asked_at) "
                                     "VALUES (?, ?, ?, ?, ?)", (question, *owner, self._clock()))
            if not question.startswith("ask:"):
                self._connection.execute("DELETE FROM questions WHERE dispatch = ? AND id LIKE ? AND answer IS NULL",
                                         (owner["dispatch"], PROVISIONAL))
            return True

    def rename_question(self, old, new):
        with self._connection:
            if self._connection.execute("SELECT 1 FROM questions WHERE id = ? UNION ALL "
                                        "SELECT 1 FROM closed_questions WHERE id = ?", (new, new)).fetchone():
                self._connection.execute("DELETE FROM questions WHERE id = ?", (old,))
            else:
                self._connection.execute("UPDATE questions SET id = ? WHERE id = ?", (new, old))

    def drop_question(self, question):
        with self._connection:
            self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))

    def hold_answer(self, question, sender, answer):
        with self._connection:
            if self._connection.execute("SELECT 1 FROM questions WHERE id = ?", (question,)).fetchone():
                self._connection.execute("UPDATE questions SET answer = COALESCE(answer, ?) WHERE id = ?",
                                         (answer, question))
                return True
            owner = self._connection.execute(OWNER, (sender, sender)).fetchone()
            if owner is not None:
                self._connection.execute("INSERT INTO questions (id, issue, role, dispatch, answer, asked_at) "
                                         "VALUES (?, ?, ?, ?, ?, ?)", (question, *owner, answer, self._clock()))
            return owner is not None

    def question_delivered(self, question, sender):
        with self._connection:
            self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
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

    def hold(self, issue):
        row = self._connection.execute("SELECT * FROM question_holds WHERE issue = ?", (issue,)).fetchone()
        return None if row is None else dict(row)

    def link_hold(self, issue, question):
        with self.question_admission():
            row = self._connection.execute(
                """SELECT role, dispatch FROM questions WHERE id = ? AND issue = ? AND NOT EXISTS (
                       SELECT 1 FROM release_fences AS fence
                       WHERE fence.issue = questions.issue AND fence.role = questions.role)""",
                (question, issue)).fetchone()
            if row is None:
                return None
            self._connection.execute("INSERT OR REPLACE INTO question_holds (issue, role, question, dispatch, linked_at) "
                                     "VALUES (?, ?, ?, ?, ?)", (issue, row["role"], question, row["dispatch"], self._clock()))
            return row["role"]

    def put_hold(self, issue, hold):
        with self._connection:
            self._connection.execute("DELETE FROM question_holds WHERE issue = ?", (issue,))
            if hold is not None:
                self._connection.execute("INSERT INTO question_holds VALUES (:issue, :role, :question, :dispatch, "
                                         ":restored, :linked_at)", hold)

    def drop_hold(self, issue, question=None):
        with self._connection:
            self._connection.execute("DELETE FROM question_holds WHERE issue = ? AND ? IN (question, '*')",
                                     (issue, question or "*"))

    def hold_resolved_for(self, issue, role, *, dispatch, terminal):
        hold = self.hold(issue)
        if hold is None:
            return None
        return hold["role"] == role and self._connection.execute(
            """SELECT 1 FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?
               AND NOT EXISTS (SELECT 1 FROM questions WHERE id = ?)""",
            (issue, role, dispatch, terminal, hold["question"])).fetchone() is not None

    def restore_hold(self, issue, question):
        with self._connection:
            self._connection.execute("UPDATE question_holds SET restored = 1 WHERE issue = ? AND question = ?",
                                     (issue, question))

    def retire_hold(self, issue, question):
        with self._connection:
            return self._connection.execute("DELETE FROM question_holds WHERE issue = ? AND question = ? AND restored",
                                            (issue, question)).rowcount == 1

    def question_holds(self):
        return {row["issue"]: row["role"] for row in self._connection.execute("SELECT issue, role FROM question_holds")}

    def fence_release(self, lease, known):
        with self.question_admission():
            if not known and self.hold(lease.issue) is not None:
                return False
            self._connection.execute("INSERT OR REPLACE INTO release_fences VALUES (?, ?, ?)",
                                     (lease.issue, lease.role, lease.session.dispatch))
            return True

    def unfence_release(self, lease):
        with self._connection:
            self._connection.execute("DELETE FROM release_fences WHERE issue = ? AND role = ? AND dispatch = ?",
                                     (lease.issue, lease.role, lease.session.dispatch))

    def open_owned_question(self, question, issue, role, *, dispatch, terminal):
        with self.question_admission():
            if not self._connection.execute(
                    "SELECT 1 FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?",
                    (issue, role, dispatch, terminal)).fetchone():
                return False
            if self.wake_in_progress(dispatch):
                return None
            self._connection.execute("INSERT OR IGNORE INTO questions (id, issue, role, dispatch, asked_at) "
                                     "VALUES (?, ?, ?, ?, ?)", (question, issue, role, dispatch, self._clock()))
            return True

    def finish_owned_question(self, question, issue, role, dispatch, sent):
        with self._connection:
            if not self._connection.execute(
                    "SELECT 1 FROM questions WHERE id = ? AND issue = ? AND role = ? AND dispatch = ? AND answer IS NULL",
                    (question, issue, role, dispatch)).fetchone():
                return False
        if sent:
            self.rename_question(question, sent)
        else:
            self.drop_question(question)
        return True


@contextmanager
def release_fence(database, lease, known):
    from . import open_project

    with open_project(database) as store:
        admitted = store.fence_release(lease, known)
    try:
        yield admitted
    finally:
        if admitted:
            with open_project(database) as store:
                store.unfence_release(lease)
