import tempfile
import unittest
from pathlib import Path

from fleet.cli.loop import projects_at as loop_projects
from fleet.cli.serve import projects_at as served_projects
from tests.config import write_workflows

EXAMPLE = (Path(__file__).resolve().parents[2] / "docs" / "config" / "fleet.toml").read_text()
MACHINE = {"accounts": {"local_host": "laptop"}, "hosts": {"desktop": {}}}


class UiReviewSettingTest(unittest.TestCase):
    def project_root(self, extra):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "fleet.toml").write_text(EXAMPLE + extra)
        (root / ".gitignore").write_text("roadmap/\n")
        write_workflows(root, "checks.yml", "release.yml")
        return root

    def test_the_loop_and_tracking_carry_the_ui_review_setting(self):
        for extra, expected in (("", True), ("\n[tickets]\nui_review = false\n", False)):
            with self.subTest(expected=expected):
                root = self.project_root(extra)
                [project] = loop_projects([root], MACHINE)
                self.assertIs(project.ui_review, expected)
                served, _ = served_projects([root])
                self.assertIs(served["example-org/example-app"].describe()["ui_review"], expected)
