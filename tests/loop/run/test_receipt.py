from types import SimpleNamespace
from unittest import TestCase

from fleet.loop.run._receipt import resolve_receipt

from .support import REPO
from .test_rounds import BRANCH

ROUND = SimpleNamespace(repository=REPO, branch=BRANCH, head_sha="a" * 40)
MATCH = {"number": 16, "state": "MERGED", "base": {"ref": "main"},
         "head": {"ref": BRANCH, "sha": ROUND.head_sha, "repo": {"full_name": REPO}}}
IMPLICIT_BASE = {key: value for key, value in MATCH.items() if key != "base"}
OLDER = {**MATCH, "number": 15, "head": {**MATCH["head"], "sha": "b" * 40}}
OPEN = {**MATCH, "state": "open"}
CLOSED = {"number": 15, "state": "closed"}
CASES = [
    ([MATCH], "settle", MATCH),
    ([OLDER, IMPLICIT_BASE], "settle", IMPLICIT_BASE),
    ([OLDER, MATCH], "settle", MATCH),
    ([OLDER, OPEN], "open", OPEN),
    ([CLOSED, OPEN], "open", OPEN),
    ([OLDER], "mismatch", OLDER),
    ([], "none", None),
    ([MATCH, {**OPEN, "number": 17}], "settle", MATCH),
    ([{**MATCH, "base": {"ref": "other"}}], "mismatch", {**MATCH, "base": {"ref": "other"}}),
]


def check_receipt(candidates, action, pull):
    for order in (candidates, candidates[::-1]):
        assert resolve_receipt(ROUND, order, default_base="main") == (action, pull)


try:
    import pytest
except ModuleNotFoundError:
    pass
else:
    test_receipt = pytest.mark.parametrize("candidates,action,pull", CASES)(check_receipt)


class ReceiptTest(TestCase):
    def test_receipts_in_unittest_discovery(self):
        for case in CASES:
            with self.subTest(case=case):
                check_receipt(*case)
