import json
import re
from types import SimpleNamespace


class FakeGh:
    def __init__(self, missing=(), fail=(), resumed=None):
        self.calls = []
        self.missing = set(missing)
        self.fail = set(fail)
        self.resumed = resumed
        self.status = None

    def __call__(self, args, payload):
        body = json.loads(payload)
        if args[1] == "graphql":
            name = re.search(r"(?:query|mutation) (\w+)", body["query"])[1]
            self.calls.append((name, body["variables"]))
            if name in self.fail:
                return self.reply(1, {"data": None, "errors": [{"message": f"{name} refused"}]})
            return self.reply(0, {"data": self.graphql(name, body["variables"])})
        self.calls.append((f"{args[2]} {args[3]}", body))
        if args[3].endswith("/comments"):
            return self.reply(0, {"html_url": "https://example.test/comment"})
        if "issue" in self.fail:
            return self.reply(1, {"message": "Validation Failed"})
        return self.reply(0, {"number": 41, "node_id": "I41", "html_url": "https://example.test/41"})

    def graphql(self, name, variables):
        if name == "Resolve":
            data = {"owner": {"projectV2": {"id": "BOARD"}}}
            for key, number in variables.items():
                if key.endswith("i"):
                    alias = key[:-1]
                    found = None if number in self.missing else {"id": f"I{number}"}
                    if alias == "target" and found:
                        found = self.resumed
                    data[alias] = {"issue": found}
            return data
        if name == "AddSubIssue":
            return {"addSubIssue": {"subIssue": {"id": variables["child"]}}}
        if name == "AddCard":
            return {"addProjectV2ItemById": {"item": {"id": "CARD"}}}
        if name == "Cards":
            return {"node": {"projectItems": {"nodes": [{"id": "CARD", "project": {"id": "BOARD"}}]}}}
        if name == "CardField":
            return {"node": {"id": "CARD", "isArchived": False,
                             "current": self.status and {"name": self.status},
                             "project": {"id": "BOARD", "field": {"id": "STATUS", "dataType": "SINGLE_SELECT",
                                         "options": [{"id": "todo", "name": "Todo"}]}}}}
        if name == "SetCardField":
            self.status = "Todo"
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "CARD"}}}
        if name == "BeforeBlocker":
            return {"viewer": {"id": "writer"}, "node": {"blockedBy": {"nodes": []},
                                                          "timelineItems": {"nodes": []}}}
        if name == "AddBlockedBy":
            event = {"id": "E" + variables["blocker"], "actor": {"id": "writer"}, "blockingIssue": {"id": variables["blocker"]}}
            return {"addBlockedBy": {"issue": {"id": variables["issue"], "timelineItems": {"nodes": [event]}}}}
        raise AssertionError(name)

    @staticmethod
    def reply(code, body):
        return SimpleNamespace(returncode=code, stdout=json.dumps(body).encode(), stderr=b"")

    def names(self):
        return [name for name, _ in self.calls]
