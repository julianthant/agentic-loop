from contextlib import contextmanager
from os import kill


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
    """CREATE TABLE IF NOT EXISTS question_wakes (
        dispatch TEXT PRIMARY KEY,
        terminal TEXT NOT NULL,
        issue INTEGER NOT NULL,
        role TEXT NOT NULL,
        pid INTEGER NOT NULL
    )""",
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


class QuestionLeases:
    @contextmanager
    def question_admission(self):
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            yield

    def wake_in_progress(self, sender):
        owner = self._connection.execute(f"SELECT pid FROM question_wakes WHERE {ASKER}", (sender,)).fetchone()
        if owner is None:
            return False
        try:
            kill(owner["pid"], 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    def claim_wake(self, lease, pid):
        self._connection.execute("INSERT OR REPLACE INTO question_wakes VALUES (?, ?, ?, ?, ?)",
                                 (lease.session.dispatch, lease.session.terminal, lease.issue, lease.role, pid))

    def release_wake(self, dispatch, pid):
        with self._connection:
            self._connection.execute("DELETE FROM question_wakes WHERE dispatch = ? AND pid = ?", (dispatch, pid))

    def open_question(self, question, sender):
        with self.question_admission():
            if self.wake_in_progress(sender):
                return None
            self._connection.execute(
                f"INSERT OR IGNORE INTO questions (id, issue, role, dispatch, asked_at) "
                f"SELECT ?, issue, role, dispatch, ? FROM leases WHERE {ASKER} ORDER BY role != 'coder' LIMIT 1",
                (question, self._clock(), sender),
            )
            return self._connection.execute("SELECT 1 FROM questions WHERE id = ?", (question,)).fetchone() is not None

    def rename_question(self, old, new):
        with self._connection:
            if self._connection.execute("SELECT 1 FROM questions WHERE id = ?", (new,)).fetchone():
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
            return bool(self._connection.execute(
                f"INSERT INTO questions (id, issue, role, dispatch, answer, asked_at) "
                f"SELECT ?, issue, role, dispatch, ?, ? FROM leases WHERE {ASKER} ORDER BY role != 'coder' LIMIT 1",
                (question, answer, self._clock(), sender),
            ).rowcount)

    def question_delivered(self, question, sender):
        with self._connection:
            self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
            return self._connection.execute(
                f"UPDATE leases SET updated_at = ?, prompted_at = NULL WHERE {ASKER}", (self._clock(), sender),
            ).rowcount

    def waiting_dispatches(self):
        return frozenset(row["dispatch"] for row in self._connection.execute(
            "SELECT dispatch FROM questions WHERE answer IS NULL"))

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
