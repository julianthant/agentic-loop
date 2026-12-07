class QuestionLeases:
    def question_answered(self, sender, answer):
        assignment = "updated_at = ?, prompted_at = NULL, answer = NULL" if answer is None else "answer = ?"
        with self._connection:
            return self._connection.execute(
                f"UPDATE leases SET {assignment} WHERE ? IN (dispatch, terminal, 'dispatch:' || dispatch)",
                (self._clock() if answer is None else answer, sender),
            ).rowcount
