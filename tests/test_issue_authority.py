import ast
from pathlib import Path
from unittest import TestCase

from tests.architecture import imports, resolved_name

ROOT = Path(__file__).resolve().parents[1] / "fleet"
DECISIONS = {
    "cli": "advise ci cleanup done finish release review verdict",
    "loop/mail": "settle",
    "loop/run": "backstop closed custody filing inputs landing_tracking parking reviews rounds settlement stray_admission tells",
}


class IssueAuthorityTest(TestCase):
    def test_decision_modules_use_the_shared_read(self):
        for folder, names in DECISIONS.items():
            for name in names.split():
                path = ROOT / folder / f"{name}.py"
                with self.subTest(module=name):
                    tree = ast.parse(path.read_text(encoding="utf-8"))
                    bindings = {local: bound for _, local, bound in imports(tree)}
                    calls = [resolved_name(node.func, bindings) for node in ast.walk(tree)
                             if isinstance(node, ast.Call)]
                    self.assertIn("fleet.loop.issue.decision_issue", calls)

    def test_only_the_shared_reader_can_consume_numbered_issue_comments(self):
        for folder in ("cli", "loop"):
            for path in (ROOT / folder).rglob("*.py"):
                if path == ROOT / "loop/issue.py":
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8"))
                bindings = {local: bound for _, local, bound in imports(tree)}
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    name = resolved_name(node.func, bindings)
                    location = f"{path.name}:{node.lineno}"
                    if name != "fleet.loop.run.landing_tracking.fresh_issue":
                        self.assertFalse(name.endswith((".issue", ".fresh_issue")), location)
                    if (name.split(".")[-1] in {"api", "sample"} and node.args
                            and isinstance(node.args[0], ast.Constant) and node.args[0].value == "issues"):
                        if path == ROOT / "cli/track.py":
                            self.assertIn(("fresh", "1"), [(kw.arg, getattr(kw.value, "value", None))
                                                          for kw in node.keywords], location)
                        else:
                            self.assertEqual([kw.arg for kw in node.keywords], ["repo"], location)
