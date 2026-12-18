import re
import tempfile
import unittest
from pathlib import Path

from fleet.config import ConfigError, load_project
from fleet.config.project import REQUIRED, TASK_PREFIXES, auto_select, check_landing_owners, ui_review
from fleet.github.tickets import TASK_BRANCHES
from tests.config import write_workflows

EXAMPLE = (Path(__file__).resolve().parents[2] / "docs" / "config" / "fleet.toml").read_text()


class ProjectConfigTest(unittest.TestCase):
    def load(self, text, workflows=("release.yml",)):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "fleet.toml").write_text(text)
            write_workflows(root, *workflows)
            return load_project(root)

    def test_example_file_loads(self):
        config = self.load(EXAMPLE)
        self.assertEqual(config["repository"], "example-org/example-app")
        self.assertEqual(config["board"], 1)
        self.assertEqual(config["hosts"]["laptop"]["checkout"], "Projects/example-app")
        self.assertEqual(config["size_ceilings"], "ceilings.json")

    def test_ui_review_is_on_unless_the_tickets_table_turns_it_off(self):
        self.assertTrue(ui_review(self.load(EXAMPLE)))
        self.assertTrue(ui_review(self.load(EXAMPLE + "\n[tickets]\nui_review = true\n")))
        self.assertFalse(ui_review(self.load(EXAMPLE + "\n[tickets]\nui_review = false\n")))
        for value in ('"no"', "0"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "'tickets.ui_review' must be true or false"):
                self.load(EXAMPLE + f"\n[tickets]\nui_review = {value}\n")

    def test_auto_select_is_on_unless_the_tickets_table_turns_it_off(self):
        self.assertTrue(auto_select(self.load(EXAMPLE)))
        self.assertTrue(auto_select(self.load(EXAMPLE + "\n[tickets]\nauto_select = true\n")))
        self.assertFalse(auto_select(self.load(EXAMPLE + "\n[tickets]\nauto_select = false\n")))
        for value in ('"no"', "0", "[]"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "'tickets.auto_select' must be true or false"):
                self.load(EXAMPLE + f"\n[tickets]\nauto_select = {value}\n")

    def test_batch_settings_are_optional_and_require_a_safe_prefix_and_workflow(self):
        prefix = 'landing_batch_prefix = "landing/batch/"\n'
        workflow = 'landing_batch_workflow = "batch.yml"\n'
        files = ("release.yml", "batch.yml")
        self.assertNotIn("landing_batch_prefix", self.load(EXAMPLE))
        config = self.load(prefix + workflow + EXAMPLE, files)
        self.assertEqual(config["landing_batch_prefix"], "landing/batch/")
        self.assertEqual(config["landing_batch_workflow"], "batch.yml")
        for partial in (prefix, workflow, prefix + workflow.replace("batch.yml", "missing.yml"),
                        prefix + workflow.replace("batch.yml", "../batch.yml"), prefix + "landing_batch_workflow = 2\n"):
            with self.subTest(partial=partial), self.assertRaisesRegex(ConfigError, "landing_batch"):
                self.load(partial + EXAMPLE, files)
        for bad in ('""', 'true', '"/"', '"-bad/"', '"bad//ref/"', '"ref..x/"', '"bad.lock/"', '"bad ref/"'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "landing_batch_prefix"):
                self.load(f"landing_batch_prefix = {bad}\n" + workflow + EXAMPLE, files)

    def test_batch_mode_is_explicit_complete_and_keeps_clear_of_other_branches(self):
        prefix = 'landing_batch_prefix = "landing/batch/"\n'
        keys = prefix + 'landing_batch_workflow = "batch.yml"\n'
        mode = 'landing_mode = "batch"\n'
        files = ("release.yml", "batch.yml")
        self.assertNotIn("landing_mode", self.load(keys + EXAMPLE, files))
        self.assertEqual(self.load(mode + keys + EXAMPLE, files)["landing_mode"], "batch")
        self.assertEqual(self.load('landing_mode = "serial"\n' + EXAMPLE)["landing_mode"], "serial")
        self.assertEqual(TASK_PREFIXES, TASK_BRANCHES)
        for bad in (mode, mode + prefix, 'landing_mode = "fast"\n' + keys, "landing_mode = true\n" + keys,
                    *(mode + keys.replace("landing/batch/", taken) for taken in ("task/batch/", "task", "dev", "main"))):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "landing_"):
                self.load(bad + EXAMPLE, files)

    def test_batch_prefix_cannot_sit_beneath_a_protected_branch(self):
        config = EXAMPLE
        for key, branch in (("base_branch", "trunk"), ("staging_branch", "stage"), ("production_branch", "release/live")):
            config = re.sub(rf'(?m)^{key} = .*$', f'{key} = "{branch}"', config)
        keys = 'landing_mode = "batch"\nlanding_batch_workflow = "batch.yml"\n'
        files = ("release.yml", "batch.yml")
        for branch in ("trunk", "stage", "release/live"):
            for prefix in (f"{branch}/", f"{branch}/batch", f"{branch}/batch/", f"{branch}/a/b/"):
                with self.subTest(prefix=prefix), self.assertRaisesRegex(ConfigError, "overlaps"):
                    self.load(f'landing_batch_prefix = "{prefix}"\n' + keys + config, files)
            for prefix in (f"{branch}-batch/", f"{branch}batch/", f"batch/{branch}/"):
                with self.subTest(prefix=prefix):
                    loaded = self.load(f'landing_batch_prefix = "{prefix}"\n' + keys + config, files)
                    self.assertEqual(loaded["landing_batch_prefix"], prefix)

    def test_one_repository_has_one_batch_lander(self):
        serial, batch = {"repository": "Org/App"}, {"repository": "org/app", "landing_mode": "batch"}
        check_landing_owners([serial, serial, batch | {"repository": "org/other"}])
        with self.assertRaisesRegex(ConfigError, "more than one project"):
            check_landing_owners([serial, batch])

    def test_extra_batch_workflows_map_dispatchable_files_to_path_globs(self):
        keys = 'landing_batch_prefix = "landing/batch/"\nlanding_batch_workflow = "batch.yml"\n'
        files = ("release.yml", "batch.yml", "package.yml")
        good = 'landing_batch_extra_workflows = { "package.yml" = ["packages/**", "pyproject.toml"] }\n'
        config = self.load(keys + good + EXAMPLE, files)
        self.assertEqual(config["landing_batch_extra_workflows"], {"package.yml": ["packages/**", "pyproject.toml"]})
        self.assertNotIn("landing_batch_extra_workflows", self.load(keys + EXAMPLE, files))
        for bad in ('["package.yml"]', '{ "package.yml" = [] }', '{ "package.yml" = "packages/**" }',
                    '{ "missing.yml" = ["packages/**"] }', '{ "../package.yml" = ["x"] }',
                    '{ "batch.yml" = ["packages/**"] }', '{ "package.yml" = ["/abs/**"] }',
                    '{ "package.yml" = ["../up/**"] }', '{ "package.yml" = [""] }', '{ "package.yml" = [3] }', '{}'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "landing_batch_extra_workflows"):
                self.load(keys + f"landing_batch_extra_workflows = {bad}\n" + EXAMPLE, files)
        with self.assertRaisesRegex(ConfigError, "landing_batch_extra_workflows"):
            self.load(good + EXAMPLE, files)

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

    def test_metadata_check_must_be_a_string(self):
        with self.assertRaisesRegex(ConfigError, "metadata_check"):
            self.load("metadata_check = true\n" + EXAMPLE)

    def test_work_dir_must_stay_inside_the_project(self):
        self.assertEqual(self.load(EXAMPLE)["work_dir"], ".work")
        for bad in ('"/abs"', '"../up"', "1", '""'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "'work_dir'"):
                self.load(EXAMPLE.replace('work_dir = ".work"', f"work_dir = {bad}"))

    def test_landing_allow_paths_accepts_only_repository_relative_paths(self):
        valid = self.load('landing_allow_paths = ["meta.json", "docs/structure.md"]\n' + EXAMPLE)
        self.assertEqual(valid["landing_allow_paths"], ["meta.json", "docs/structure.md"])
        for bad in ('"meta.json"', '[1]', '[""]', '["."]', '["/abs"]', '["dir/../meta.json"]', '["C:/abs"]',
                    r"['dir\..\meta.json']"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "landing_allow_paths"):
                self.load(f"landing_allow_paths = {bad}\n" + EXAMPLE)

    def test_tickets_always_allowed_accepts_only_repository_relative_pathspecs(self):
        valid = self.load(EXAMPLE + '\n[tickets]\nalways_allowed = ["**/AGENTS.md", "docs/reference/"]\n')
        self.assertEqual(valid["tickets"]["always_allowed"], ["**/AGENTS.md", "docs/reference/"])
        for bad in ('"AGENTS.md"', '[1]', '[""]', '["/abs"]', '["docs/../x"]', '["a b"]', '[":(glob)x"]'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "tickets.always_allowed"):
                self.load(EXAMPLE + f"\n[tickets]\nalways_allowed = {bad}\n")

    def test_tickets_name_in_pr_body_accepts_only_repository_relative_pathspecs(self):
        valid = self.load(EXAMPLE + '\n[tickets]\nname_in_pr_body = ["helpers/*-baseline.json"]\n')
        self.assertEqual(valid["tickets"]["name_in_pr_body"], ["helpers/*-baseline.json"])
        for bad in ('"a.json"', '["/abs"]', '["a b"]'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "tickets.name_in_pr_body"):
                self.load(EXAMPLE + f"\n[tickets]\nname_in_pr_body = {bad}\n")

    def test_tickets_person_gates_lists_gate_names(self):
        valid = self.load(EXAMPLE + '\n[tickets]\nperson_gates = ["operator preview", "store review"]\n')
        self.assertEqual(valid["tickets"]["person_gates"], ["operator preview", "store review"])
        for bad in ('"operator preview"', '[1]', '[""]', '["  "]'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "tickets.person_gates"):
                self.load(EXAMPLE + f"\n[tickets]\nperson_gates = {bad}\n")

    def test_full_suite_needs_a_command_a_limit_and_the_runner_checkout(self):
        wsl = '\n[hosts.wsl]\ncheckout = "app"\n'
        table = '\n[full_suite]\ncommand = ["run"]\n'
        self.assertEqual(self.load(EXAMPLE + wsl + table)["full_suite"], {"command": ["run"]})
        for bad, key in ((table.replace('["run"]', '"run"'), "full_suite.command"),
                         (table.replace('["run"]', "[]"), "full_suite.command"),
                         (table + "timeout_minutes = 0\n", "full_suite.timeout_minutes"),
                         (table + "newly_red_limit = 0\n", "full_suite.newly_red_limit"),
                         (table + "daily_ticket_cap = true\n", "full_suite.daily_ticket_cap"),
                         (table + "milestone = 1\n", "full_suite.milestone"),
                         (table + "parent = 9\n", "full_suite.parent")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, key):
                self.load(EXAMPLE + wsl + bad)
        with self.assertRaisesRegex(ConfigError, "hosts.wsl.checkout"):
            self.load(EXAMPLE + table)

    def test_quiet_start_accepts_only_booleans_and_release(self):
        config = EXAMPLE + '\n[custody.window]\nhost = "laptop"\nquiet_start = '
        for value in ("true", "false", '"release"'):
            self.load(config + value)
        for value in ("1", "0", '"true"', '"started"', "[]", "{}"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, r"custody\.window\.quiet_start"):
                self.load(config + value)

    def test_custody_resource_needs_a_project_host(self):
        valid = self.load(EXAMPLE + '\n[custody.window]\nhost = "laptop"\n')
        self.assertEqual(valid["custody"]["window"]["host"], "laptop")
        for bad in ("", 'host = "elsewhere"', "host = 1"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "custody.window.host"):
                self.load(EXAMPLE + f"\n[custody.window]\n{bad}\n")

    def test_release_workflow_may_name_several_workflow_files(self):
        files = ("staging.yml", "production.yaml", "codeql.yml")
        text = EXAMPLE.replace('release_workflow = "release.yml"',
                               'release_workflow = ["staging.yml", "production.yaml", "codeql.yml"]')
        self.assertEqual(self.load(text, files)["release_workflow"], list(files))
        self.assertEqual(self.load(EXAMPLE)["release_workflow"], "release.yml")

        single = EXAMPLE.replace('"release.yml"', '["release.yml"]')
        self.assertEqual(self.load(single)["release_workflow"], ["release.yml"])

    def test_release_workflow_refuses_partial_unknown_or_repeated_names(self):
        files = ("staging.yml", "codeql.yml")
        for bad in ('"staging"', '"missing.yml"', '""', '"workflows/staging.yml"', '[]',
                    '["Staging"]', '["staging"]', '["workflows/staging.yml"]', '["missing.yml"]',
                    '["staging.yml", "staging.yml"]', '["staging.yml", 1]', "1"):
            text = EXAMPLE.replace('release_workflow = "release.yml"', f"release_workflow = {bad}")
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "'release_workflow'"):
                self.load(text, files)

    def test_missing_file_is_refused(self):
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(ConfigError, "missing"):
            load_project(Path(folder))
