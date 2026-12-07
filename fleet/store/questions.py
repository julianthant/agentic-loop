ANSWERS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS answers (
        issue INTEGER NOT NULL,
        role TEXT NOT NULL,
        answer TEXT NOT NULL,
        PRIMARY KEY (issue, role)
    )""",
    """CREATE TRIGGER IF NOT EXISTS delete_lease_answer AFTER DELETE ON leases
    BEGIN
        DELETE FROM answers WHERE issue = OLD.issue AND role = OLD.role;
    END""",
    """CREATE TRIGGER IF NOT EXISTS replace_lease_answer AFTER UPDATE OF dispatch, terminal ON leases
    WHEN OLD.dispatch != NEW.dispatch OR OLD.terminal != NEW.terminal
    BEGIN
        DELETE FROM answers WHERE issue = OLD.issue AND role = OLD.role;
    END""",
)

ASKER = "? IN (dispatch, terminal, 'dispatch:' || dispatch)"


class QuestionLeases:
    def question_answered(self, sender, answer):
        with self._connection:
            if answer is None:
                return self._connection.execute(
                    f"UPDATE leases SET updated_at = ?, prompted_at = NULL WHERE {ASKER}", (self._clock(), sender),
                ).rowcount
            return self._connection.execute(
                f"INSERT OR REPLACE INTO answers SELECT issue, role, ? FROM leases WHERE {ASKER}", (answer, sender),
            ).rowcount

    def answers(self):
        return {(row["issue"], row["role"]): row["answer"]
                for row in self._connection.execute("SELECT issue, role, answer FROM answers")}
