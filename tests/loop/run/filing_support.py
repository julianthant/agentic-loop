import json
import re

from tests.github.fake import FakeGh


class Board(FakeGh):
    def __init__(self):
        super().__init__()
        self.created, self.states, self.labels, self.repository_labels = [], {}, {}, set()
        self.drop_labels = self.lose_create = self.lose_comment = self.carded = False
        self.older, self.foreign = {}, {}

    def __call__(self, args, payload):
        if args[1] == "graphql":
            self.carded = self.carded or "mutation AddCard" in json.loads(payload)["query"]
            return super().__call__(args, payload)
        method, path, body = args[2], args[3], json.loads(payload)
        if path.endswith("/comments"):
            reply = super().__call__(args, payload)
            lost, self.lose_comment = self.lose_comment, False
            return self.reply(1, {"message": "reply lost"}) if lost else reply
        self.calls.append((f"{method} {path}", body))
        if "/labels" in path:
            if method == "POST":
                self.repository_labels.add(body["name"])
            found = method == "POST" or path.rsplit("/", 1)[1] in self.repository_labels
            return self.reply(0, {"name": "auto-filed"}) if found else self.reply(1, {"message": "Not Found"})
        if method == "POST":
            if "issue" in self.fail:
                return self.reply(1, {"message": "Validation Failed"})
            number = 41 + len(self.created)
            self.created.append(body | {"number": number})
            self.labels[number] = [] if self.drop_labels else body["labels"]
            if self.lose_create:
                self.lose_create = False
                return self.reply(1, {"message": "reply lost"})
        else:
            number = int(path.rsplit("/", 1)[1])
            if method == "PATCH":
                self.labels[number] = body["labels"]
        return self.reply(0, {"number": number, "node_id": f"I{number}", "html_url": f"https://example.test/{number}",
                              "labels": [{"name": name} for name in self.labels.get(number, ["auto-filed"])]})

    def graphql(self, name, variables):
        if name == "OpenIssues":
            nodes = [{"number": row["number"], "body": row["body"], "viewerDidAuthor": True,
                      "labels": {"nodes": [{"name": label} for label in self.labels[row["number"]]]}}
                     for row in self.created if self.states.get(row["number"], "open") == "open"]
            return {"repository": {"issues": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
        if name == "Receipt":
            number = variables["number"]
            bodies = [body for issue, body in self.comments() if issue == number] + self.older.get(number, [])
            end = len(bodies) if variables["before"] is None else int(variables["before"])
            start = max(0, end - 100)
            return {"repository": {"issue": {
                "state": self.states.get(number, "open").upper(),
                "labels": {"nodes": [{"name": label} for label in self.labels.get(number, ["auto-filed"])]},
                "comments": {"nodes": [{"body": body, "viewerDidAuthor": True} for body in bodies[start:end]]
                             + [{"body": body, "viewerDidAuthor": False} for body in self.foreign.get(number, [])],
                             "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)}}}}}
        if name == "Resolve" and "targeti" in variables:
            number = variables["targeti"]
            self.resumed = {"id": f"I{number}", "number": number, "url": f"https://example.test/{number}",
                            "state": "OPEN", "milestone": {"number": 2}, "parent": None,
                            "projectItems": {"nodes": [{"id": "CARD", "project": {"id": "BOARD"}}] if self.carded else []},
                            "blockedBy": {"nodes": []}}
        return super().graphql(name, variables)

    def comments(self):
        return [(int(match[1]), body["body"]) for name, body in self.calls
                if (match := re.search(r"/issues/(\d+)/comments$", name))]
