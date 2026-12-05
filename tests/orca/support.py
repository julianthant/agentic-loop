import base64
import hashlib
import json
import zlib
from shlex import split


class Runner:
    """Records each command line and answers with queued replies."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


def ok(result):
    return 0, json.dumps({"ok": True, "result": result})


class PairedRunner:
    def __init__(self, *replies, corrupt=False):
        self.runner = Runner(*replies)
        self.calls = []
        self.commands = []
        self.corrupt = corrupt

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        if argv[1:3] == ["repo", "list"]:
            return ok({"repos": [{"path": "/checkouts/project"}]})
        if argv[1:3] == ["terminal", "create"]:
            command = split(argv[argv.index("--command") + 1])
            self.request = json.loads(base64.b64decode(command[-2]))
            self.nonce = command[-1]
            self.commands.append(self.request)
            return ok({"terminal": {"handle": "scratch"}})
        if argv[1:3] == ["terminal", "read"]:
            code, stdout = self.runner(self.request, timeout)
            raw = stdout.encode()
            digest = hashlib.sha256(raw if not self.corrupt else b"torn").hexdigest()
            encoded = base64.b64encode(zlib.compress(raw)).decode()
            return ok({"terminal": {"tail": [
                f"echo {self.nonce} END 0 {digest}", f"{self.nonce} {encoded}",
                f"{self.nonce} END {code} {digest}",
            ]}})
        if argv[1:3] == ["terminal", "close"]:
            return ok({})
        return self.runner(argv, timeout)
