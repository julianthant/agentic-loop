from datetime import datetime, timezone

from .support import LoopCase


class ParkedCase(LoopCase):
    def check_repeatedly(self):
        for _ in range(4):
            self.check()

    def ruling(self, author, at, number=4):
        comments = self.tracking.rows[number - 1].setdefault("comments", [])
        comments.append({
            "id": 1000 * number + len(comments), "author_association": author, "body": "Ruling: proceed.",
            "created_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
        })

    def wakes(self):
        terminals = {f"term_old_{number}" for number in range(1, 5)}
        return [(verb, target) for verb, fields in self.orcas["mac"].calls
                if verb in ("send_text", "send_mail", "stop_worker")
                and (target := fields.get("to", fields.get("terminal"))) in terminals]
