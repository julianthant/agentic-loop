import tempfile
import unittest
from pathlib import Path

from fleet.config import ConfigError, load_project
from fleet.config.project import REQUIRED

EXAMPLE = (Path(__file__).resolve().parents[2] / "docs" / "config" / "fleet.toml").read_text()


class ProjectConfigTest(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "fleet.toml").write_text(text)
            return load_project(root)

    def test_example_file_loads(self):
        config = self.load(EXAMPLE)
        self.assertEqual(config["repository"], "example-org/example-app")
        self.assertEqual(config["board"], 1)
        self.assertEqual(config["hosts"]["laptop"]["checkout"], "Projects/example-app")
        self.assertEqual(config["size_ceilings"], "ceilings.json")

    def test_repository_file_loads(self):
        load_project(Path(__file__).resolve().parents[2])

    def test_each_missing_required_key_names_itself(self):
        lines = EXAMPLE.splitlines()
        for key in REQUIRED:
            if key == "hosts":
                text = "\n".join(line for line in lines if not line.startswith(("[hosts", "checkout")))
            else:
                text = "\n".join(line for line in lines if not line.startswith(f"{key} ="))
            with self.subTest(key=key), self.assertRaisesRegex(ConfigError, f"missing required key '{key}'"):
                self.load(text)

    def test_host_without_checkout_names_the_key(self):
        with self.assertRaisesRegex(ConfigError, "'hosts.laptop.checkout'"):
            self.load(EXAMPLE.replace('checkout = "Projects/example-app"', ""))

    def test_wrong_type_is_refused(self):
        with self.assertRaisesRegex(ConfigError, "'board' must be a int"):
            self.load(EXAMPLE.replace("board = 1", 'board = "1"'))

    def test_work_dir_must_stay_inside_the_project(self):
        self.assertEqual(self.load(EXAMPLE)["work_dir"], ".work")
        for bad in ('"/abs"', '"../up"', "1", '""'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "'work_dir'"):
                self.load(EXAMPLE.replace('work_dir = ".work"', f"work_dir = {bad}"))

    def test_missing_file_is_refused(self):
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(ConfigError, "missing"):
            load_project(Path(folder))
