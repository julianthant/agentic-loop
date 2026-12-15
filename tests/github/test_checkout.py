from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.github.checkout import fast_forward, git


class CheckoutTest(TestCase):
    def test_branch_switch_during_final_status_prevents_merge(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.assertEqual(git(root, "init", "-b", "main")[0], 0)
        fetched = False

        def run(path, *args):
            nonlocal fetched
            if "fetch" in args:
                fetched = True
                return 0, ""
            self.assertNotIn("merge", args)
            result = git(path, *args)
            if args[0] == "status" and fetched:
                self.assertEqual(git(path, "symbolic-ref", "HEAD", "refs/heads/task/other")[0], 0)
            return result

        self.assertEqual(fast_forward(root, "main", run).state, "skipped: on task/other, not main")
