from contextlib import contextmanager
from os import getpid, kill

from .errors import StoreError
from .lease_rows import LeaseNotFound
from .releases import Releases

QUESTIONS_SCHEMA = (
    "DROP TRIGGER IF EXISTS delete_lease_answer",
    "DROP TRIGGER IF EXISTS replace_lease_answer",
    "DROP TABLE IF EXISTS answers",
    """CREATE TABLE IF NOT EXISTS questions (
        id TEXT PRIMARY KEY,
        issue INTEGER NOT NULL, role TEXT NOT NULL, dispatch TEXT NOT NULL,
        answer TEXT,
        launch TEXT,
        asked_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS question_launches (launch TEXT PRIMARY KEY, dispatch TEXT)""",
    "DROP TABLE IF EXISTS question_wakes",
    """CREATE TABLE IF NOT EXISTS question_claims (
        dispatch TEXT PRIMARY KEY, terminal TEXT NOT NULL, pid INTEGER NOT NULL, token TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS closed_questions (id TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS retired_questions (id TEXT PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS coder_questions (id TEXT PRIMARY KEY, issue INTEGER NOT NULL, dispatch TEXT NOT NULL,
        terminal TEXT NOT NULL, asked_at REAL NOT NULL, forward_id TEXT, rulings TEXT NOT NULL DEFAULT '[]',
        passed INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TRIGGER IF NOT EXISTS release_coder_questions AFTER DELETE ON leases WHEN OLD.role = 'coder'
    BEGIN DELETE FROM coder_questions WHERE issue = OLD.issue; END""",
    "CREATE TABLE IF NOT EXISTS question_deliveries (id TEXT PRIMARY KEY, dispatch TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS question_sends (
        id TEXT PRIMARY KEY, dispatch TEXT NOT NULL, terminal TEXT NOT NULL, host TEXT NOT NULL,
        request TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS question_replacements (dispatch TEXT PRIMARY KEY, request TEXT NOT NULL)",
    """DELETE FROM question_launches WHERE launch IN
        (SELECT request FROM question_replacements WHERE dispatch NOT IN (SELECT dispatch FROM leases))""",
    "DELETE FROM question_replacements WHERE dispatch NOT IN (SELECT dispatch FROM leases)",
    """CREATE TRIGGER IF NOT EXISTS release_question_replacement AFTER DELETE ON leases
    BEGIN
        DELETE FROM question_launches WHERE launch IN (SELECT request FROM question_replacements WHERE dispatch = OLD.dispatch);
        DELETE FROM question_replacements WHERE dispatch = OLD.dispatch;
    END""",
    """CREATE TABLE IF NOT EXISTS question_seats (
        issue INTEGER NOT NULL, role TEXT NOT NULL, dispatch TEXT NOT NULL, terminal TEXT NOT NULL,
        PRIMARY KEY (issue, role, dispatch))""",
    """CREATE TRIGGER IF NOT EXISTS remember_question_seat AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN INSERT OR IGNORE INTO question_seats VALUES (OLD.issue, OLD.role, OLD.dispatch, OLD.terminal); END""",
    """CREATE TABLE IF NOT EXISTS release_fences (
        issue INTEGER NOT NULL, role TEXT NOT NULL, dispatch TEXT NOT NULL, terminal TEXT NOT NULL, pid INTEGER NOT NULL,
        PRIMARY KEY (issue, role)
    )""",
    """CREATE TABLE IF NOT EXISTS question_receipts (id TEXT PRIMARY KEY, terminal TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS cancel_release_fences AFTER DELETE ON leases
    BEGIN DELETE FROM release_fences WHERE issue = OLD.issue AND role = OLD.role; END""",
    "DROP TRIGGER IF EXISTS cancel_question_holds",
    "DROP TRIGGER IF EXISTS cancel_lease_questions",
    """CREATE TRIGGER IF NOT EXISTS retire_lease_questions AFTER DELETE ON leases BEGIN
        INSERT OR IGNORE INTO retired_questions SELECT id FROM questions
            WHERE issue = OLD.issue AND role = OLD.role AND answer IS NULL;
        DELETE FROM questions WHERE issue = OLD.issue AND role = OLD.role;
        INSERT OR IGNORE INTO question_seats VALUES (OLD.issue, OLD.role, OLD.dispatch, OLD.terminal);
    END""",
    """CREATE TRIGGER IF NOT EXISTS retire_replaced_questions AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch BEGIN
        INSERT OR IGNORE INTO retired_questions SELECT id FROM questions
            WHERE issue = OLD.issue AND role = OLD.role AND dispatch = OLD.dispatch AND answer IS NULL;
    END""",
    "DROP TRIGGER IF EXISTS take_launch_answers",
    """CREATE TRIGGER IF NOT EXISTS close_launch_answers AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN
        UPDATE questions SET launch = NULL WHERE launch IN
            (SELECT request FROM question_replacements WHERE dispatch = OLD.dispatch)
            AND launch IN (SELECT launch FROM question_launches WHERE dispatch IS NOT NULL AND dispatch != NEW.dispatch);
        DELETE FROM question_replacements WHERE dispatch = OLD.dispatch;
        INSERT OR IGNORE INTO closed_questions SELECT id FROM questions WHERE issue = NEW.issue AND role = NEW.role
            AND launch IN (SELECT launch FROM question_launches WHERE dispatch = NEW.dispatch);
        DELETE FROM questions WHERE issue = NEW.issue AND role = NEW.role
            AND launch IN (SELECT launch FROM question_launches WHERE dispatch = NEW.dispatch);
    END""",
)

ASKER = "? IN (dispatch, terminal, 'dispatch:' || dispatch)"
ALIASES = """SELECT issue, role, dispatch, terminal, dispatch AS current, 0 AS rank FROM leases
    UNION ALL
    SELECT seat.issue, seat.role, seat.dispatch, displaced.terminal, leases.dispatch, 1
        FROM prior_lease_seats AS seat JOIN leases USING (issue, role)
        LEFT JOIN displaced_seats AS displaced ON displaced.dispatch = seat.dispatch
    UNION ALL
    SELECT seat.issue, seat.role, seat.dispatch, seat.terminal, leases.dispatch, 1
        FROM question_seats AS seat JOIN leases USING (issue, role)"""
PREFERRED = "ORDER BY rank, role != 'coder', issue"
OWNER = f"SELECT issue, role, dispatch, current FROM ({ALIASES}) WHERE {ASKER} {PREFERRED} LIMIT 1"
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
        owner = self._connection.execute(OWNER, (sender,)).fetchone()
        return owner is not None and self._wake_for_dispatch(owner["current"], mine)

    def _wake_for_dispatch(self, dispatch, mine):
        claim = self._connection.execute(
            "SELECT pid, token FROM question_claims WHERE dispatch = ?", (dispatch,)).fetchone()
        if claim is None:
            return False
        return claim["token"] in mine if mine is not None and claim["pid"] == getpid() else _alive(claim["pid"])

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
            if self._connection.execute("SELECT 1 FROM closed_questions WHERE id = ?", (question,)).fetchone():
                return True
            owner = self._connection.execute(OWNER, (sender,)).fetchone()
            if owner is None:
                return False
            if self._wake_for_dispatch(owner["current"], mine):
                return None
            self._connection.execute("INSERT OR IGNORE INTO questions (id, issue, role, dispatch, asked_at) "
                                     "VALUES (?, ?, ?, ?, ?)", (question, *tuple(owner)[:3], self._clock()))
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
        with self.question_admission():
            if self._connection.execute("SELECT 1 FROM closed_questions WHERE id = ?", (question,)).fetchone():
                return True
            if self._connection.execute("SELECT 1 FROM questions WHERE id = ?", (question,)).fetchone():
                self._connection.execute("UPDATE questions SET answer = COALESCE(answer, ?) WHERE id = ?",
                                         (answer, question))
                return True
            owner = self._connection.execute(OWNER, (sender,)).fetchone()
            if owner is not None:
                self._connection.execute("INSERT INTO questions (id, issue, role, dispatch, answer, asked_at) "
                                         "VALUES (?, ?, ?, ?, ?, ?)", (question, *tuple(owner)[:3], answer, self._clock()))
            return owner is not None

    def question_delivered(self, question, sender, *, wake=True):
        with self._connection:
            self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
            fresh = self._connection.execute("INSERT OR IGNORE INTO closed_questions VALUES (?)", (question,))
            if not fresh.rowcount:
                return 0
            return self.note_answer(sender, question, wake=wake)

    def waiting_dispatches(self):
        return frozenset(row["dispatch"] for row in self._connection.execute(
            "SELECT dispatch FROM questions JOIN leases USING (issue, role, dispatch) "
            "WHERE answer IS NULL AND (id NOT LIKE ? OR asked_at > ?)",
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

    def old_delivery(self, question):
        return self._connection.execute(
            """SELECT delivery.dispatch, COALESCE(leases.host, displaced.host) AS host
               FROM question_deliveries AS delivery LEFT JOIN leases ON leases.dispatch = delivery.dispatch
               LEFT JOIN displaced_seats AS displaced ON displaced.dispatch = delivery.dispatch WHERE delivery.id = ?""",
            (question,)).fetchone()

    def take_late(self, question, *, subject="Answer to your question", prefix=""):
        with self.question_admission():
            send = self._connection.execute(
                "SELECT dispatch, terminal, host, request, subject, body FROM question_sends WHERE id = ?",
                (question,)).fetchone()
            if send is not None:
                return tuple(send)
            if self.old_delivery(question) is not None:
                return None
            row = self._connection.execute(
                f"""SELECT leases.dispatch, leases.terminal, leases.host, answer FROM questions {LATE}
                    WHERE questions.id = ? AND questions.launch IS NULL AND NOT EXISTS
                        (SELECT 1 FROM question_replacements WHERE dispatch = leases.dispatch)""",
                (question,)).fetchone()
            if row is None:
                return None
            dispatch, terminal, host, answer = row
            send = (dispatch, terminal, host, f"fleet:mail:late:{question}:{dispatch}", subject, prefix + answer)
            self._connection.execute("INSERT INTO question_sends VALUES (?, ?, ?, ?, ?, ?, ?)", (question, *send))
            return send

    def settle_late(self, question, dispatch):
        with self.question_admission():
            if not self._connection.execute("DELETE FROM question_sends WHERE id = ? AND dispatch = ?",
                                            (question, dispatch)).rowcount:
                return False
            self._connection.execute("DELETE FROM questions WHERE id = ?", (question,))
            self._connection.execute("INSERT OR IGNORE INTO closed_questions VALUES (?)", (question,))
            self.note_answer(dispatch, question)
            return True

    def reject_late(self, question, dispatch):
        with self._connection:
            self._connection.execute("DELETE FROM question_sends WHERE id = ? AND dispatch = ?", (question, dispatch))

    def seat_aliases(self):
        aliases = {}
        for row in self._connection.execute(f"SELECT issue, role, dispatch, terminal FROM ({ALIASES}) {PREFERRED}"):
            for name in (row["dispatch"], f"dispatch:{row['dispatch']}", row["terminal"]):
                if name:
                    aliases.setdefault(name, (row["issue"], row["role"]))
        return aliases

    def retired_questions(self, candidates):
        query = """SELECT 1 FROM retired_questions WHERE id = :id UNION ALL SELECT 1 WHERE :asker IN
                       (SELECT dispatch FROM prior_lease_seats UNION ALL SELECT terminal FROM question_seats
                        UNION ALL SELECT terminal FROM displaced_seats)
                   AND NOT EXISTS (SELECT 1 FROM leases WHERE :asker IN (dispatch, terminal)) LIMIT 1"""
        return {question for question, sender in candidates.items() if self._connection.execute(
            query, {"id": question, "asker": sender.removeprefix("dispatch:")}).fetchone()}

    def question_ids(self, lease):
        rows = self._connection.execute(
            """SELECT id, answer FROM questions WHERE issue = ? AND role = ?
               AND (answer IS NOT NULL OR dispatch = ? AND (id NOT LIKE ? OR asked_at > ?))""",
            (lease.issue, lease.role, lease.session.dispatch, PROVISIONAL, self._clock() - PROVISIONAL_SECONDS)).fetchall()
        return ({row["id"] for row in rows if row["answer"] is not None},
                {row["id"] for row in rows if row["answer"] is None})

    def _reserve_replacement(self, issue, role, dispatch, request):
        if self._connection.execute(
            """SELECT 1 FROM questions WHERE issue = ? AND role = ? AND id IN
                   (SELECT id FROM question_sends UNION ALL SELECT id FROM question_deliveries)""",
            (issue, role)).fetchone():
            raise StoreError("the successor has an unsettled question delivery")
        self._connection.execute("INSERT OR IGNORE INTO question_replacements VALUES (?, ?)", (dispatch, request))
        if self.replacement_request(dispatch) != request:
            raise StoreError("a different worker replacement still holds question custody")

    def reserve_replacement(self, issue, role, request, *, frozen_dispatch=None):
        with self.question_admission():
            current = self._session(issue, role)
            if frozen_dispatch is not None and (not current or current.dispatch != frozen_dispatch
                                                or self.replacement_request(frozen_dispatch) != request):
                raise StoreError("the frozen brief lost question custody before reservation")
            if current:
                self._reserve_replacement(issue, role, current.dispatch, request)
                return current.dispatch

    def replacement_request(self, dispatch):
        row = self._connection.execute("SELECT request FROM question_replacements WHERE dispatch = ?", (dispatch,)).fetchone()
        return row and row["request"]

    def cancel_replacement(self, request):
        with self.question_admission():
            if self._connection.execute("DELETE FROM question_replacements WHERE request = ?", (request,)).rowcount:
                self._connection.execute("UPDATE questions SET launch = NULL WHERE launch = ?", (request,))
                self._connection.execute("DELETE FROM question_launches WHERE launch = ?", (request,))

    def freeze_brief(self, lease, launch):
        with self.question_admission():
            current = self._session(lease.issue, lease.role)
            if not current or (current.dispatch, current.terminal) != (lease.session.dispatch, lease.session.terminal):
                raise StoreError("the lease changed before the launch could claim question custody")
            self._reserve_replacement(lease.issue, lease.role, lease.session.dispatch, launch)
            if self._connection.execute("INSERT OR IGNORE INTO question_launches (launch) VALUES (?)",
                                        (launch,)).rowcount:
                self._connection.execute(
                    "UPDATE questions SET launch = ? WHERE issue = ? AND role = ? AND answer IS NOT NULL AND launch IS NULL",
                    (launch, lease.issue, lease.role))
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
            owner = self._connection.execute("SELECT dispatch, terminal FROM leases WHERE issue = ? AND role = ?",
                                             (issue, role)).fetchone()
            if owner is None:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")
            if tuple(owner) != (dispatch, terminal):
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
            if role == "coder":
                self.track_question(question, issue, dispatch, terminal)
            return True

    def finish_owned_question(self, question, issue, role, dispatch, terminal, sent):
        with self.question_admission():
            if self._receipt(question) != (issue, role, dispatch, terminal) or not self._connection.execute(
                    "SELECT 1 FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?",
                    (issue, role, dispatch, terminal)).fetchone():
                return False
            self.settle_sent_question(question, sent)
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
    try:
        kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True
