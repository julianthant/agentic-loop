from fleet.tracking.poller import IssueFlights


class FakePoller:
    def __init__(self):
        self.stage = "Todo"
        self.requested_revision = self.seen_revision = 0
        self.issue_flights = IssueFlights(lambda: 100)

    def invalidate_card(self, repository, number):
        self.requested_revision += 1
        return self.requested_revision

    def issue_snapshot(self, repository, number):
        return self.snapshot(repository), self.seen_revision, 0

    def list_snapshot(self, repository):
        return self.snapshot(repository), lambda number: self.cached_comments(repository, number)

    def snapshot(self, repository):
        issue = {"number": 7, "body": repository, "type": {"name": "Task"}}
        detail = {"cards": [{"id": "card", "stage": {"name": self.stage}}],
                  "card_revision": self.seen_revision}
        sources = {"issues": {7: issue}, "issue_details": {7: detail},
                   "pulls": {}, "runs": {}, "milestones": {}, "heads": {}}
        return {name: {"data": data, "last_good_at": 100, "age_seconds": 0, "stale": False, "error": None}
                for name, data in sources.items()}

    def sources(self, repository):
        return {name: {key: value for key, value in sample.items() if key != "data"}
                for name, sample in self.snapshot(repository).items()}

    def status(self):
        return {"next_poll_at": {"team/project": 103}, "rest": {"available": 10}}

    def issue(self, repository, number, *, caller="issues"):
        return None

    def comments(self, repository, number):
        return [{"body": "A comment", "id": 1}]
