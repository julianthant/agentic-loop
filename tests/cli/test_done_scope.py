import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli.done_scope import scope_problem
from fleet.github.checkout import git
from fleet.github.tickets import owned_pathspecs
from tests.config import write_workflows

CONFIG = """repository = "team/app"
board = 1
base_branch = "development"
task_ci_workflow = "ci.yml"
release_workflow = "ci.yml"
staging_branch = "staging"
production_branch = "main"

[hosts.mac]
checkout = "app"

[tickets]
always_allowed = ["**/AGENTS.md", "docs/reference/", "baselines/"]
name_in_pr_body = ["baselines/*.json"]
"""


def run(path, *args):
    code, output = git(path, "-c", "user.name=t", "-c", "user.email=t@t", *args)
    if code:
        raise AssertionError(output)
    return output


def commit(path, files, message):
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    run(path, "add", "-A")
    run(path, "commit", "-qm", message)
    return run(path, "rev-parse", "HEAD")


class OwnedPathsLineTest(unittest.TestCase):
    def test_a_pathspec_list_is_read_and_prose_is_not(self):
        cases = {
            "Owned paths: `src/a.ts`, tests/a.test.ts, `src/b/`": ["src/a.ts", "tests/a.test.ts", "src/b/"],
            "Owned paths: `tests/**/a*.test.ts`": ["tests/**/a*.test.ts"],
            "Owned paths: none": [],
            "Owned paths: the reported test files and their modules.": None,
            "Owned paths: `docs/a.md` (only the table)": None,
            "Owned paths: ../outside, src/a.ts": None,
            "Owned paths: /abs/a.ts": None,
            "Kind: backend": None,
        }
        for line, expected in cases.items():
            with self.subTest(line=line):
                self.assertEqual(owned_pathspecs(f"# t\n\nOutcome: x\n{line}\n"), expected)


class OutsideOwnedPathsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin, self.worktree, self.project = root / "origin.git", root / "worktree", root / "project"
        run(root, "init", "-q", "--bare", "-b", "development", str(self.origin))
        run(root, "clone", "-q", str(self.origin), str(self.worktree))
        run(self.worktree, "checkout", "-qb", "development")
        commit(self.worktree, {"src/a.ts": "a", "src/b.ts": "b", "README.md": "r"}, "base")
        run(self.worktree, "push", "-q", "origin", "development")
        run(self.worktree, "checkout", "-qb", "task/app/lane")
        self.ticket = self.project / "roadmap" / "tickets" / "7"
        self.ticket.mkdir(parents=True)
        write_workflows(self.project, "ci.yml")
        (self.project / "fleet.toml").write_text(CONFIG)

    def problem(self, owned, files):
        sha = commit(self.worktree, files, "change")
        args = SimpleNamespace(repo="team/app", issue=7, pushed=sha)
        output = io.StringIO()
        with redirect_stderr(output):
            problem = scope_problem(self.project, self.ticket, self.worktree, args, {"body": f"Owned paths: {owned}\n"})
        return problem, output.getvalue()

    def test_changes_inside_owned_and_always_allowed_paths_pass(self):
        files = {"src/a.ts": "A", "AGENTS.md": "x", "src/AGENTS.md": "y", "docs/reference/r.md": "z"}
        self.assertEqual(self.problem("`src/a.ts`", files), (None, ""))

    def test_an_unnamed_change_outside_owned_paths_is_refused_by_name(self):
        problem, _ = self.problem("`src/a.ts`", {"src/a.ts": "A", "src/b.ts": "B", "README.md": "R"})
        self.assertIn("outside the ticket's Owned paths: README.md, src/b.ts.", problem)

    def test_a_change_named_in_the_pr_body_passes(self):
        (self.ticket / "pr-body.md").write_text("Edits `src/b.ts` because the import moved.\n")
        self.assertEqual(self.problem("src/a.ts", {"src/a.ts": "A", "src/b.ts": "B"}), (None, ""))

    def test_none_owns_nothing_and_a_rename_counts_both_paths(self):
        run(self.worktree, "mv", "src/b.ts", "src/c.ts")
        problem, _ = self.problem("none", {})
        self.assertIn("src/b.ts, src/c.ts", problem)

    def test_base_changes_merged_into_the_branch_are_not_the_tickets(self):
        run(self.worktree, "checkout", "-q", "development")
        commit(self.worktree, {"src/b.ts": "from base"}, "base moves")
        run(self.worktree, "push", "-q", "origin", "development")
        run(self.worktree, "checkout", "-q", "task/app/lane")
        run(self.worktree, "merge", "-q", "--no-edit", "development")
        run(self.worktree, "checkout", "-q", "development")
        commit(self.worktree, {"README.md": "later base"}, "base moves again")
        run(self.worktree, "push", "-q", "origin", "development")
        run(self.worktree, "checkout", "-q", "task/app/lane")
        self.assertEqual(self.problem("src/a.ts", {"src/a.ts": "A"}), (None, ""))

    def test_a_prose_line_skips_the_check_with_a_notice(self):
        problem, notice = self.problem("the dashboard model and its tests", {"README.md": "R"})
        self.assertIsNone(problem)
        self.assertIn("not a pathspec list", notice)

    def test_a_listed_file_must_be_named_even_when_owned_or_always_allowed(self):
        problem, _ = self.problem("`src/a.ts`", {"src/a.ts": "A", "baselines/shape.json": "{}"})
        self.assertEqual(problem, "pr-body.md must name each changed baselines/shape.json, with what changed in it")
        (self.ticket / "pr-body.md").write_text("Lowers `baselines/shape.json` for src/a.ts.\n")
        self.assertEqual(self.problem("`src/a.ts`", {"baselines/shape.json": "{ }"}), (None, ""))

    def test_a_prose_line_still_checks_listed_files_and_both_refusals_are_reported(self):
        problem, notice = self.problem("the dashboard model", {"baselines/shape.json": "{}"})
        self.assertIn("must name each changed baselines/shape.json", problem)
        self.assertIn("not a pathspec list", notice)
        problem, _ = self.problem("`src/a.ts`", {"src/b.ts": "B", "baselines/dup.json": "{}"})
        self.assertEqual(problem.count("; "), 1)
        self.assertIn("Owned paths: src/b.ts.", problem)


INVESTIGATION = "Stop when: Post a diagnosis and send it with fleet ask.\nOwned paths: none\nGate: none\n"
BEFORE, AFTER = "2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"


def ruling(body, at="2026-01-01T00:00:00Z"):
    return {"body": body, "author_association": "OWNER", "created_at": at, "updated_at": at}


class FollowUpScopeTest(unittest.TestCase):
    def setUp(self):
        OutsideOwnedPathsTest.setUp(self)
        self.base = run(self.worktree, "rev-parse", "HEAD")
        self.grant = ruling("Ruling: approved follow-up for #7\nOutcome: a.ts reads once\nOwned paths: src/a.ts, tests/")
        self.evidence = ruling(f"Evidence: diagnosis\nRead at {self.base}.", BEFORE)

    def hand_back(self, files, *comments, body=INVESTIGATION):
        sha = commit(self.worktree, files, "change")
        args = SimpleNamespace(repo="team/app", issue=7, pushed=sha)
        with redirect_stderr(io.StringIO()):
            return scope_problem(self.project, self.ticket, self.worktree, args,
                                 {"body": body, "comments": list(comments)})

    def test_the_approved_fix_is_handed_back(self):
        self.assertIsNone(self.hand_back({"src/a.ts": "A", "tests/a.test.ts": "t"}, self.grant, self.evidence))

    def test_a_push_without_a_current_grant_is_refused(self):
        stop = ruling("Ruling: leave src/a.ts alone.", "2026-01-02T00:00:00Z")
        kept = ruling("Ruling: stop the fix.\nFollow-up: unchanged", "2026-01-02T00:00:00Z")
        withdrawn = ruling(self.grant["body"] + "\nRuling: withdrawn. Do not edit.")
        for comments in ((), (self.evidence,), (ruling("Ruling: approved, fix src/a.ts."), self.evidence),
                         (self.grant, self.evidence, stop), (self.grant, self.evidence, kept),
                         (withdrawn, self.evidence)):
            with self.subTest(comments=comments):
                (self.ticket / "pr-body.md").write_text("Edits `src/a.ts` because of the diagnosis.\n")
                problem = self.hand_back({"src/a.ts": f"A{len(comments)}{comments}"}, *comments)
                self.assertIn("read-only investigation", problem)
                self.assertIn("fleet ask --findings", problem)

    def test_a_stop_line_that_only_mentions_a_push_still_needs_a_grant(self):
        (self.ticket / "pr-body.md").write_text("Edits `src/a.ts` because of the diagnosis.\n")
        for text in ("Report why the pushed head failed CI.",
                     "Document the failure of `fleet done --pushed` and send the diagnosis."):
            with self.subTest(text=text):
                body = INVESTIGATION.replace("Post a diagnosis and send it with fleet ask.", text)
                self.assertIn("read-only investigation", self.hand_back({"src/a.ts": text}, body=body))

    def test_an_explicit_handback_keeps_the_pr_body_exception(self):
        (self.ticket / "pr-body.md").write_text("Edits `src/a.ts` because of the import.\n")
        body = INVESTIGATION.replace("Post a diagnosis and send it with fleet ask.",
                                     "Hand the pushed head to Fleet with `fleet done --pushed <sha>`.")
        self.assertIsNone(self.hand_back({"src/a.ts": "A"}, body=body))

    def committed_at(self, at, files):
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": at}):
            commit(self.worktree, files, "dated change")

    def test_a_fix_committed_before_its_first_grant_is_refused(self):
        self.committed_at("2025-12-31T00:00:00Z", {"src/a.ts": "A"})
        problem = self.hand_back({"tests/a.test.ts": "t"}, self.grant, self.evidence)
        self.assertIn("that no grant covered at the time: src/a.ts", problem)
        self.assertNotIn("no diagnosis", problem)

    def test_a_fix_committed_after_the_diagnosis_and_the_grant_is_handed_back(self):
        self.committed_at("2026-01-01T00:00:01Z", {"src/a.ts": "A"})
        self.assertIsNone(self.hand_back({"tests/a.test.ts": "t"}, self.grant, self.evidence))

    def test_a_wider_grant_keeps_earlier_work_and_covers_only_later_work(self):
        wider = ruling(self.grant["body"] + ", src/b.ts", "2026-01-03T00:00:00Z")
        self.committed_at("2026-01-02T00:00:00Z", {"src/a.ts": "A"})
        self.assertIsNone(self.hand_back({"src/b.ts": "B"}, self.grant, self.evidence, wider))
        self.committed_at("2026-01-02T00:00:00Z", {"src/b.ts": "early"})
        self.assertIn("that no grant covered at the time: src/b.ts",
                      self.hand_back({"src/b.ts": "B"}, self.grant, self.evidence, wider))

    def test_work_done_while_a_grant_was_withdrawn_is_not_covered_by_the_next_one(self):
        stop = ruling("Ruling: stop the fix.", "2026-01-02T00:00:00Z")
        self.committed_at("2026-01-03T00:00:00Z", {"src/a.ts": "A"})
        again = self.grant | {"created_at": "2026-01-04T00:00:00Z", "updated_at": "2026-01-04T00:00:00Z"}
        self.assertIn("that no grant covered at the time: src/a.ts",
                      self.hand_back({"tests/a.test.ts": "t"}, self.grant, self.evidence, stop, again))

    def paused(self, *days):
        bodies = ("Ruling: stop the fix.", "Ruling: follow-up for #7 unchanged.")
        return [self.grant, self.evidence, *(ruling(bodies[number % 2], f"2026-01-{day:02}T00:00:00Z")
                                             for number, day in enumerate(days))]

    def test_a_continuation_resumes_the_grant_without_covering_the_pause(self):
        comments = self.paused(3, 5, 7, 9)
        for day, text in ((2, "before"), (6, "between the pauses"), (10, "after")):
            self.committed_at(f"2026-01-{day:02}T00:00:00Z", {"src/a.ts": text})
            with self.subTest(allowed=text):
                self.assertIsNone(self.hand_back({"tests/a.test.ts": text}, *comments))
        for day in (4, 8):
            start = run(self.worktree, "rev-parse", "HEAD")
            self.committed_at(f"2026-01-{day:02}T00:00:00Z", {"src/a.ts": f"paused on {day}"})
            with self.subTest(refused=day):
                self.assertIn("that no grant covered at the time: src/a.ts",
                              self.hand_back({"tests/a.test.ts": str(day)}, *comments))
            run(self.worktree, "reset", "-q", "--hard", start)

    def test_a_stop_edited_later_still_pauses_from_when_it_was_posted(self):
        comments = self.paused(3, 7)
        comments[2] = comments[2] | {"updated_at": "2026-01-05T00:00:00Z"}
        self.committed_at("2026-01-04T00:00:00Z", {"src/a.ts": "A"})
        self.assertIn("that no grant covered at the time", self.hand_back({"tests/a.test.ts": "t"}, *comments))

    def test_an_edited_stop_keeps_its_first_pause_when_another_stop_came_between(self):
        comments = self.paused(2, 6)
        comments[2] = comments[2] | {"updated_at": "2026-01-05T00:00:00Z"}
        comments.append(ruling("Ruling: stop the fix again.", "2026-01-04T00:00:00Z"))
        start = run(self.worktree, "rev-parse", "HEAD")
        for day in (3, 5):
            self.committed_at(f"2026-01-{day:02}T00:00:00Z", {"src/a.ts": f"paused on {day}"})
            with self.subTest(refused=day):
                self.assertIn("that no grant covered at the time: src/a.ts",
                              self.hand_back({"tests/a.test.ts": str(day)}, *comments))
            run(self.worktree, "reset", "-q", "--hard", start)
        self.committed_at("2026-01-07T00:00:00Z", {"src/a.ts": "resumed"})
        self.assertIsNone(self.hand_back({"tests/a.test.ts": "t"}, *comments))

    def test_a_stop_edited_after_the_continuation_pauses_again(self):
        comments = self.paused(2, 4)
        comments[2] = comments[2] | {"updated_at": "2026-01-06T00:00:00Z"}
        self.committed_at("2026-01-05T00:00:00Z", {"src/a.ts": "A"})
        self.assertIn("read-only investigation", self.hand_back({"tests/a.test.ts": "t"}, *comments))
        comments.append(ruling("Ruling: follow-up for #7 unchanged.", "2026-01-08T00:00:00Z"))
        self.assertIsNone(self.hand_back({"tests/a.test.ts": "u"}, *comments))
        self.committed_at("2026-01-07T00:00:00Z", {"src/a.ts": "B"})
        self.assertIn("that no grant covered at the time: src/a.ts",
                      self.hand_back({"tests/a.test.ts": "v"}, *comments))

    def test_an_unapproved_change_is_refused_even_after_it_is_reverted(self):
        narrow, evidence, _ = self.tests_only_then_wider()
        start = run(self.worktree, "rev-parse", "HEAD")

        def in_a_commit():
            commit(self.worktree, {"src/a.ts": "unapproved"}, "fix")

        def in_a_merge():
            self.merge_base_at("2026-01-03T00:00:00Z", {"README.md": "newer"}, {"src/a.ts": "unapproved"})

        for change in (in_a_commit, in_a_merge):
            with self.subTest(change=change.__name__):
                self.committed_at("2026-01-02T00:00:00Z", {"tests/a.test.ts": "t"})
                change()
                commit(self.worktree, {"src/a.ts": "a"}, "revert")
                problem = self.hand_back({"tests/a.test.ts": "u"}, narrow, evidence)
                self.assertIn("that no grant covered at the time: src/a.ts", problem)
                self.assertNotIn("outside the approved follow-up", problem)
            run(self.worktree, "reset", "-q", "--hard", start)

    def merge_base_at(self, at, base_files, resolution):
        run(self.worktree, "checkout", "-q", "development")
        moved = commit(self.worktree, base_files, "base moves")
        run(self.worktree, "push", "-q", "origin", "development")
        run(self.worktree, "checkout", "-q", "task/app/lane")
        git(self.worktree, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff", "--no-commit", "development")
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": at}):
            commit(self.worktree, resolution, "merge the base")
        return moved

    def tests_only_then_wider(self):
        narrow = ruling(self.grant["body"].replace("src/a.ts, tests/", "tests/"))
        return narrow, self.evidence, ruling(self.grant["body"], "2026-01-05T00:00:00Z")

    def test_a_fix_made_in_a_merge_before_the_wider_grant_is_refused(self):
        comments = self.tests_only_then_wider()
        self.committed_at("2026-01-02T00:00:00Z", {"tests/a.test.ts": "t"})
        self.merge_base_at("2026-01-03T00:00:00Z", {"README.md": "newer"}, {"src/a.ts": "fixed in the merge"})
        self.assertIn("that no grant covered at the time: src/a.ts", self.hand_back({"tests/a.test.ts": "u"}, *comments))

    def test_a_merge_that_drops_the_bases_change_counts_as_its_own_change(self):
        comments = self.tests_only_then_wider()
        self.committed_at("2026-01-02T00:00:00Z", {"tests/a.test.ts": "t"})
        self.merge_base_at("2026-01-03T00:00:00Z", {"src/a.ts": "newer"}, {"src/a.ts": "a"})
        self.assertIn("that no grant covered at the time: src/a.ts", self.hand_back({"tests/a.test.ts": "u"}, *comments))

    def test_a_clean_base_merge_brings_no_change_of_its_own(self):
        comments = self.tests_only_then_wider()
        self.committed_at("2026-01-02T00:00:00Z", {"tests/a.test.ts": "t"})
        self.merge_base_at("2026-01-03T00:00:00Z", {"src/a.ts": "newer on the base"}, {})
        self.assertIsNone(self.hand_back({"tests/a.test.ts": "u"}, *comments))

    def test_a_conflict_resolved_to_the_bases_file_is_not_the_tickets_change(self):
        comments = self.paused(3, 5)
        self.committed_at("2026-01-02T00:00:00Z", {"src/a.ts": "mine"})
        self.merge_base_at("2026-01-04T00:00:00Z", {"src/a.ts": "theirs"}, {"src/a.ts": "theirs"})
        self.assertIsNone(self.hand_back({"tests/a.test.ts": "u"}, *comments))

    def test_a_fix_that_starts_in_a_merge_needs_the_diagnosis_first(self):
        moved = self.merge_base_at("2026-01-03T00:00:00Z", {"README.md": "newer"}, {"src/a.ts": "fixed in the merge"})
        late = ruling(f"Evidence: diagnosis\nRead at {moved}.", "2026-01-04T00:00:00Z")
        self.assertIn("no diagnosis was recorded before the first commit",
                      self.hand_back({"tests/a.test.ts": "t"}, self.grant, late))
        early = ruling(late["body"], "2026-01-02T00:00:00Z")
        self.assertIsNone(self.hand_back({"tests/a.test.ts": "u"}, self.grant, early))

    def test_a_merge_of_several_branches_holds_the_handback(self):
        for name in ("one", "two"):
            run(self.worktree, "checkout", "-qb", name, self.base)
            commit(self.worktree, {f"tests/{name}.ts": name}, name)
        run(self.worktree, "checkout", "-q", "task/app/lane")
        commit(self.worktree, {"tests/a.test.ts": "t"}, "own")
        run(self.worktree, "merge", "-q", "--no-edit", "one", "two")
        with self.assertRaisesRegex(OSError, "could not tell what the merge"):
            self.hand_back({"src/a.ts": "A"}, self.grant, self.evidence)

    def test_a_path_beyond_the_grant_is_refused_even_when_named_or_always_allowed(self):
        (self.ticket / "pr-body.md").write_text("Edits `src/b.ts` and AGENTS.md because the import moved.\n")
        problem = self.hand_back({"src/a.ts": "A", "src/b.ts": "B", "AGENTS.md": "x"}, self.grant, self.evidence)
        self.assertIn("outside the approved follow-up: AGENTS.md, src/b.ts.", problem)

    def test_a_listed_file_inside_the_grant_must_still_be_named(self):
        grant = ruling(self.grant["body"] + ", baselines/shape.json")
        problem = self.hand_back({"baselines/shape.json": "{}"}, grant, self.evidence)
        self.assertIn("pr-body.md must name each changed baselines/shape.json", problem)

    def test_a_configured_approval_path_cannot_be_granted(self):
        (self.project / "fleet.toml").write_text('operator_approval_paths = ["src/a.ts"]\n' + CONFIG)
        self.assertIn("protected", self.hand_back({"src/a.ts": "A"}, self.grant, self.evidence))

    def test_missing_late_or_stale_evidence_is_refused(self):
        run(self.worktree, "checkout", "-q", "--orphan", "elsewhere")
        unrelated = commit(self.worktree, {"src/a.ts": "other"}, "unrelated")
        run(self.worktree, "checkout", "-q", "task/app/lane")
        fix = commit(self.worktree, {"src/a.ts": "first"}, "first")
        stale = [(), (ruling(self.evidence["body"], AFTER),), (ruling("Evidence: diagnosis\nI read the code.", BEFORE),),
                 (ruling(f"Evidence: diagnosis\nRead at {unrelated}.", BEFORE),),
                 (ruling(f"Evidence: diagnosis\nRead at {fix}.", BEFORE),),
                 (self.evidence | {"updated_at": AFTER},),
                 (self.evidence | {"author_association": "NONE"},)]
        for number, comments in enumerate(stale):
            with self.subTest(comments=comments):
                problem = self.hand_back({"src/a.ts": str(number)}, self.grant, *comments)
                self.assertIn("no diagnosis was recorded before the first commit", problem)
        self.assertIsNone(self.hand_back({"src/a.ts": "done"}, self.grant, self.evidence))

    def move_base(self, files):
        run(self.worktree, "checkout", "-q", "development")
        moved = commit(self.worktree, files, "base moves")
        run(self.worktree, "push", "-q", "origin", "development")
        run(self.worktree, "checkout", "-q", "task/app/lane")
        run(self.worktree, "merge", "-q", "--no-edit", "development")
        return moved

    def test_a_diagnosis_from_before_a_base_change_to_the_granted_files_is_refused(self):
        moved = self.move_base({"src/a.ts": "rewritten on the base"})
        problem = self.hand_back({"src/a.ts": "fixed"}, self.grant, self.evidence)
        self.assertIn("no diagnosis was recorded before the first commit", problem)
        self.assertIsNone(self.hand_back({"src/a.ts": "fixed again"}, self.grant, self.evidence,
                                         ruling(f"Evidence: diagnosis\nRead at {moved}.", BEFORE)))

    def test_a_diagnosis_survives_an_unrelated_base_change_and_one_merged_after_the_fix_began(self):
        self.move_base({"README.md": "unrelated"})
        self.assertIsNone(self.hand_back({"src/a.ts": "fixed"}, self.grant, self.evidence))
        self.move_base({"tests/new.test.ts": "added on the base"})
        self.assertIsNone(self.hand_back({"src/a.ts": "fixed again"}, self.grant, self.evidence))
