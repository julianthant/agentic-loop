import base64
import hashlib
import json
import zlib
from shlex import split
from textwrap import wrap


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
    def __init__(self, *replies, corrupt=False, preview=None, retained=2000):
        self.runner = Runner(*replies)
        self.calls = []
        self.commands = []
        self.corrupt = corrupt
        self.preview = preview
        self.retained = retained
        self.output = None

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
            if not self.preview or self.output is None:
                self.output = self.runner(self.request, timeout)
            code, stdout = self.output
            raw = stdout.encode()
            digest = hashlib.sha256(raw if not self.corrupt else b"torn").hexdigest()
            encoded = base64.b64encode(zlib.compress(raw)).decode()
            if self.preview:
                return ok({"terminal": self.bounded(argv, [
                    "$ python3", *(f"{self.nonce} {chunk}" for chunk in wrap(encoded, 48)),
                    f"{self.nonce} END {code} {digest}",
                ])})
            return ok({"terminal": {"tail": [
                f"echo {self.nonce} END 0 {digest}", f"{self.nonce} {encoded}",
                f"{self.nonce} END {code} {digest}",
            ]}})
        if argv[1:3] == ["terminal", "close"]:
            return ok({})
        return self.runner(argv, timeout)

    def bounded(self, argv, lines):
        oldest, latest = max(0, len(lines) - self.retained), len(lines) - 1
        if "--cursor" not in argv:
            start = max(oldest, len(lines) - self.preview)
            return {"tail": lines[start:], "limited": start > oldest, "truncated": False,
                    "oldestCursor": str(oldest), "nextCursor": str(latest), "latestCursor": str(latest)}
        start = max(oldest, int(argv[argv.index("--cursor") + 1]))
        end = min(len(lines), start + self.preview)
        return {"tail": lines[start:end], "limited": end < len(lines), "truncated": start > 0,
                "oldestCursor": str(oldest), "nextCursor": str(min(end, latest)), "latestCursor": str(latest)}


def served_project(case):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from fleet.tracking.api import Project, Tracking

    root = Path(case.enterContext(TemporaryDirectory()))
    tracking = Tracking({"org/repo": Project(root / "project.db")}, None, accounts_database=root / "accounts.db")
    tracking.register_projects()
    case.enterContext(patch("fleet.loop.run.ownership.local_store", return_value=tracking.accounts))


def target(terminal="failed-pane"):
    return ok({"terminalResource": {"terminalHandle": terminal}})
