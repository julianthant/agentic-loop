import unittest

from fleet.orca import OrcaError
from fleet.orca.fake import FakeOrca


def start(orca, request="k", **overrides):
    fields = dict(worktree="/w", agent="codex", model="sol", effort="medium",
                  brief="b", title="#4 coder", request=request, run="run_1", account="active")
    return orca.start_worker(**{**fields, **overrides})


class FakeOrcaTest(unittest.TestCase):
    def test_repeated_start_with_the_same_key_returns_the_first_result(self):
        orca = FakeOrca()
        first = start(orca)
        self.assertEqual(start(orca, title="other"), first)
        self.assertNotEqual(start(orca, request="k2"), first)
        self.assertEqual(len(orca.workers), 2)

    def test_records_every_call(self):
        orca = FakeOrca()
        started = start(orca)
        orca.send_text(started["terminal"], "hi")
        orca.rename_tab(started["terminal"], "new")
        orca.stop_worker(started["dispatch"])
        self.assertEqual([name for name, _ in orca.calls],
                         ["start_worker", "send_text", "rename_tab", "stop_worker"])
        self.assertEqual(orca.calls[1], ("send_text", {"terminal": started["terminal"], "text": "hi"}))

    def test_a_refused_attempt_records_the_call_but_creates_no_worker(self):
        orca = FakeOrca()

        def refuse():
            orca.send_text("term_0", "fence")
            raise OrcaError("account held")

        with self.assertRaises(OrcaError):
            start(orca, before_start=refuse)
        self.assertEqual([name for name, _ in orca.calls], ["start_worker", "send_text"])
        self.assertEqual(orca.workers, [])
        start(orca)
        self.assertEqual([name for name, _ in orca.calls], ["start_worker", "send_text", "start_worker"])

    def test_preparation_updates_the_recorded_attempt(self):
        orca = FakeOrca()
        seen = []

        def prepare():
            seen.append([name for name, _ in orca.calls])
            orca.send_text("term_0", "fence")
            return "/prepared", "prepared brief"

        start(orca, before_start=prepare)
        self.assertEqual(seen, [["start_worker"]])
        self.assertEqual([name for name, _ in orca.calls], ["start_worker", "send_text"])
        self.assertEqual((orca.calls[0][1]["worktree"], orca.calls[0][1]["brief"]),
                         ("/prepared", "prepared brief"))

    def test_a_queued_start_failure_precedes_preparation(self):
        orca = FakeOrca()
        orca.fail_next("start_worker")

        def refuse():
            raise OrcaError("account held")

        with self.assertRaisesRegex(OrcaError, "start_worker failed"):
            start(orca, before_start=refuse)
        with self.assertRaisesRegex(OrcaError, "account held"):
            start(orca, before_start=refuse)
        self.assertEqual(orca.workers, [])

    def test_lists_workers_of_a_run(self):
        orca = FakeOrca()
        start(orca, run="run_1")
        start(orca, request="k2", run="run_2")
        self.assertEqual([w["run"] for w in orca.list_workers("run_1")], ["run_1"])

    def test_queued_failure_raises_once(self):
        orca = FakeOrca()
        orca.fail_next("send_text")
        with self.assertRaises(OrcaError):
            orca.send_text("term_1", "hi")
        orca.send_text("term_1", "hi")

    def test_screens_and_terminals(self):
        orca = FakeOrca()
        orca.screens["term_1"] = ["x", "y", "z"]
        self.assertEqual(orca.read_tail("term_1", lines=2), ["y", "z"])
        handle = orca.open_terminal(worktree="/r", title="fleet loop", command="fleet loop")
        self.assertEqual(orca.titles[handle], "fleet loop")

    def test_a_down_host_fails_every_call(self):
        orca = FakeOrca()
        orca.ping()
        orca.down = True
        for call in (orca.ping, lambda: orca.send_text("term_1", "hi")):
            with self.assertRaises(OrcaError):
                call()

    def test_the_same_branch_gives_the_same_worktree(self):
        orca = FakeOrca()
        first = orca.ensure_worktree(repo="/r", branch="task/a", base="main", issue=1)
        self.assertEqual(orca.ensure_worktree(repo="/r", branch="task/a", base="main", issue=1), first)


if __name__ == "__main__":
    unittest.main()
