import ast
import unittest
from pathlib import Path

from tests.architecture import imports, resolved_name


class ReplayOwnershipTest(unittest.TestCase):
    def test_only_replay_worker_starts_orca_workers_and_handles_dead_receipts(self):
        root = Path(__file__).resolve().parents[2] / "fleet"
        starts, catches = [], []
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            bindings = {local: bound for _, local, bound in imports(tree)}
            module = path.relative_to(root).as_posix()
            seam = {node for fn in tree.body if isinstance(fn, ast.FunctionDef) and fn.name == "replay_worker"
                    for node in ast.walk(fn)}
            for node in ast.walk(tree):
                owner = module, node in seam
                if isinstance(node, ast.Attribute) and node.attr == "start_worker":
                    if resolved_name(node, bindings) != "fleet.loop.run.actions.start_worker":
                        starts.append(owner)
                if isinstance(node, ast.ExceptHandler) and node.type:
                    if any(resolved_name(item, bindings).split(".")[-1] == "WorkerTerminalGone"
                           for item in ast.walk(node.type)):
                        catches.append(owner)
        self.assertEqual(starts, [("orca/launch.py", True)])
        self.assertEqual(catches, starts)
