from fleet.github.tickets import ticket_lines
from fleet.store.runs import runner_state, unfiled_runs
from tests.loop.run.filing_support import CONFIG, FilingFixture


class FilingLimitTest(FilingFixture):
    def test_a_cause_at_the_file_limit_is_filed_in_full_within_githubs_limit(self):
        paths = ["/".join(("tests", "d" * 200, "e" * 200, "f" * 200, f"test_{number}.py")) for number in range(10)]
        sha = self.commit_files(paths)
        merges = [f"{number:040x}" for number in range(600)]
        self.record(self.GREEN, [], passed=paths)
        self.file()
        self.record(sha, [{"path": path, "error": "boom"} for path in paths], merges=merges,
                    retry={path: "boom" if number else None for number, path in enumerate(paths)})
        self.file()
        body = self.gh.created[0]["body"]
        self.assertLessEqual(len(body), 65536)
        self.assertEqual(ticket_lines(body)["Owned paths"], ", ".join(paths))
        self.assertEqual(ticket_lines(body)["Skills"], "diagnose")
        for number, path in enumerate(paths):
            outcome = "first run: fail, rerun: fail" if number else "flaky, first run: fail, rerun: pass"
            self.assertIn(f"`{path}`: {outcome}", body)
        for merge in merges:
            self.assertIn(f"- {merge}", body)

    def test_a_merge_list_too_large_for_the_body_is_named_by_its_exact_range(self):
        paths = ["/".join(("tests", "d" * 200, "e" * 200, "f" * 200, f"test_{number}.py")) for number in range(10)]
        sha = self.commit_files(paths)
        merges = [f"{number:040x}" for number in range(5000)]
        self.record(self.GREEN, [], passed=paths)
        self.file()
        self.record(sha, [{"path": path, "error": "boom"} for path in paths], merges=merges)
        self.file()
        body = self.gh.created[0]["body"]
        self.assertLessEqual(len(body), 65536)
        command = f"git log --first-parent --merges --format=%H {self.GREEN}..{sha}"
        self.assertIn(f"5000 merges, too many to list here. `{command}` lists them all.", body)
        self.assertNotIn(merges[0], body)
        for path in paths:
            self.assertIn(f"`{path}`: first run: fail, rerun: fail", body)
        self.assertEqual(unfiled_runs(self.database), [])

    def test_a_cause_over_the_file_limit_stops_all_writes_for_its_run(self):
        paths = [f"tests/many/test_{number}.py" for number in range(11)]
        sha = self.commit_files(paths)
        self.green_then_red({"tests/test_a.py": "old"})
        self.gh.calls.clear()
        red = [{"path": path, "error": "boom"} for path in paths]
        self.record(sha, red + [{"path": "tests/test_b.py", "error": "other"}], passed=["tests/test_a.py"])
        self.file()
        self.assertEqual((self.gh.calls, unfiled_runs(self.database)), ([], []))
        self.assertIn("12 newly red files exceed the limit of 10", runner_state(self.database)["breaker"]["reason"])

    def test_a_surrounding_space_never_selects_another_milestone(self):
        self.milestones = {"4": {"number": 4, "title": "Full suite", "state": "open"}}
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.file({**CONFIG, "full_suite": CONFIG["full_suite"] | {"milestone": "Full suite "}})
        self.assertEqual(self.gh.created, [])
        self.assertIn("no open milestone titled 'Full suite '", self.logs[0])

    def test_the_configured_milestone_title_keeps_its_spacing(self):
        self.milestones = {"3": {"number": 3, "title": "Full  suite", "state": "open"},
                           "4": {"number": 4, "title": "Full suite", "state": "open"}}
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.file({**CONFIG, "full_suite": CONFIG["full_suite"] | {"milestone": "Full  suite"}})
        self.assertEqual(self.gh.created[0]["milestone"], 3)

    def test_a_milestone_of_two_lines_is_refused(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.file({**CONFIG, "full_suite": CONFIG["full_suite"] | {"milestone": "First cut\nextra"}})
        self.assertEqual(self.gh.calls, [])
        self.assertIn("must be one line", self.logs[0])
