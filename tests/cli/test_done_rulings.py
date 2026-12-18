import io
import os
import tempfile
import unittest
from argparse import ArgumentParser
from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from fleet import journal
from fleet.cli import done
from fleet.cli.track import TrackingError
from fleet.github.checkout import git
from tests.config import write_workflows

CONFIG = """repository = "team/app"
board = 1
base_branch = "main"
task_ci_workflow = "ci.yml"
release_workflow = "ci.yml"
staging_branch = "main"
production_branch = "main"

[hosts.mac]
checkout = "app"
"""

BODY = """Outcome: x
Owned paths: `src/`
Acceptance:
- [ ] An empty diff is refused (seam: `fleet done` CLI).
- [x] An unmapped ruling is refused
  and named in the refusal.
- [ ] The skill text is updated.

Skills: tdd
- [ ] Not an acceptance item.
"""


def run(path, *args):
    code, output = git(path, "-c", "user.name=t", "-c", "user.email=t@t", *args)
    if code:
        raise AssertionError(output)
    return output


def comment(body, association="OWNER", number=1, created_at=None, updated_at=None):
    row = {"id": number, "body": body, "author_association": association,
           "html_url": f"https://github.test/team/app/issues/7#issuecomment-{number}"}
    if created_at is not None:
        row["created_at"] = created_at
    if updated_at is not None:
        row["updated_at"] = updated_at
    return row


RULINGS = [comment("Ruling: keep the old flag for one release", number=11),
           comment("Ruling: outsider says skip the tests", "NONE", number=12),
           comment("A note, not a ruling", number=13),
           comment("Ruling: name the base in the refusal", "MEMBER", number=14)]


class DoneRulingsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.origin, self.worktree, self.project = root / "origin.git", root / "worktree", root / "project"
        run(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        run(root, "clone", "-q", str(self.origin), str(self.worktree))
        run(self.worktree, "checkout", "-qb", "main")
        self.base = self.commit({"src/a.py": "a"}, "base")
        run(self.worktree, "push", "-q", "origin", "main")
        run(self.worktree, "checkout", "-qb", "task/app/lane")
        self.ticket = self.project / "roadmap" / "tickets" / "7"
        self.ticket.mkdir(parents=True)
        write_workflows(self.project, "ci.yml")
        (self.project / "fleet.toml").write_text(CONFIG)
        self.enterContext(chdir(self.worktree))
        self.enterContext(patch.dict(os.environ, {
            "FLEET_DISPATCH_ID": "ctx_coder", "ORCA_TERMINAL_HANDLE": "pane-coder", "FLEET_ROLE": "coder",
            "FLEET_PROJECT": str(self.project), "FLEET_REPO": "team/app", "FLEET_ISSUE": "7"}))
        self.api = self.enterContext(patch("fleet.cli.done.api", Mock()))
        self.issue = {"body": BODY, "comments": list(RULINGS)}
        self.enterContext(patch("fleet.cli.done.decision_issue", side_effect=lambda *args: self.issue))

    def commit(self, files, message):
        for name, text in files.items():
            (self.worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (self.worktree / name).write_text(text)
        run(self.worktree, "add", "-A")
        run(self.worktree, "commit", "-q", "--allow-empty", "-m", message)
        return run(self.worktree, "rev-parse", "HEAD")

    def hand_back(self, sha, mapping="", before=""):
        progress = f"Pushed {sha}.\n{before}\n## Ruling map\n{mapping}\n## Next\nNothing.\n"
        (self.ticket / "progress.md").write_text(progress)
        parser = ArgumentParser()
        done.add_parser(parser.add_subparsers())
        args = parser.parse_args(["done", "--pushed", sha])
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            code = args.run_done(args)
        return code, errors.getvalue()

    def test_a_head_with_no_net_change_is_refused_naming_base_and_head(self):
        for sha in (self.base, self.commit({}, "empty retry")):
            with self.subTest(sha=sha):
                code, errors = self.hand_back(sha)
                self.assertEqual(code, 1)
                self.assertIn(f"{sha} has no change against origin/main", errors)
                self.assertIn("A read-only investigation pushes nothing", errors)
        self.api.assert_not_called()

    def test_a_changed_head_on_an_issue_without_rulings_or_acceptance_is_handed_back(self):
        self.issue = {"body": "Outcome: x\nOwned paths: `src/`\n", "comments": []}
        sha = self.commit({"src/a.py": "b"}, "work")
        self.assertEqual(self.hand_back(sha), (0, ""))
        self.api.assert_called_once()

    def test_each_trusted_ruling_and_acceptance_item_must_be_mapped(self):
        work = self.commit({"src/a.py": "b"}, "work")
        sha = self.commit({"src/b.py": "c"}, "more")
        mapping = (f"- Acceptance 1: {work}\n- Acceptance 2: {sha[:10]}\n"
                   f"- Acceptance 3: https://github.test/team/app/issues/7#issuecomment-99\n"
                   f"- Ruling 1: {work[:12]}\n")
        code, errors = self.hand_back(sha, mapping)
        self.assertEqual(code, 1)
        self.assertIn("Ruling 2 (https://github.test/team/app/issues/7#issuecomment-14: "
                      "name the base in the refusal)", errors)
        self.assertNotIn("Acceptance 1 (", errors)
        self.assertNotIn("Acceptance 3 (", errors)
        self.assertNotIn("outsider", errors)
        self.api.assert_not_called()
        self.assertEqual(self.hand_back(sha, mapping + f"- Ruling 2: {sha}\n"), (0, ""))
        self.api.assert_called_once()

    def test_an_acceptance_item_is_named_and_a_target_outside_the_branch_does_not_map_it(self):
        sha = self.commit({"src/a.py": "b"}, "work")
        run(self.worktree, "checkout", "-q", "main")
        elsewhere = self.commit({"src/z.py": "z"}, "not on the branch")
        run(self.worktree, "checkout", "-q", "task/app/lane")
        mapping = (f"- Acceptance 1: {sha}\n- Acceptance 2: {elsewhere}\n- Acceptance 3: done\n"
                   f"- Ruling 1: {sha}\n- Ruling 2: {sha}\n")
        code, errors = self.hand_back(sha, mapping)
        self.assertEqual(code, 1)
        self.assertIn("Acceptance 2 (An unmapped ruling is refused and named in the refusal.)", errors)
        self.assertIn("Acceptance 3 (The skill text is updated.)", errors)
        self.assertNotIn("Acceptance 1", errors)
        self.assertNotIn("Ruling 1", errors)

    def test_a_mapping_outside_the_ruling_map_section_does_not_count(self):
        sha = self.commit({"src/a.py": "b"}, "work")
        mapping = "".join(f"- Acceptance {n}: {sha}\n" for n in (1, 2, 3)) + f"- Ruling 2: {sha}\n"
        code, errors = self.hand_back(sha, mapping, before=f"- Ruling 1: {sha}\n")
        self.assertEqual(code, 1)
        self.assertIn("Ruling 1 (https://github.test/team/app/issues/7#issuecomment-11: "
                      "keep the old flag for one release)", errors)

    def test_blank_lines_and_marker_changes_do_not_end_the_acceptance_list(self):
        sha = self.commit({"src/a.py": "b"}, "work")
        rulings = f"- Ruling 1: {sha}\n- Ruling 2: {sha}\n"
        layouts = {"blank after the heading": "Acceptance:\n\n- [ ] First\n- [ ] Second\n- [ ] Third\n\nSkills: tdd\n",
                   "blank between items": "Acceptance:\n- [ ] First\n- [ ] Second\n\n- [ ] Third\nSkills: tdd\n",
                   "ordered": "Acceptance:\n1. [ ] First\n2. [ ] Second\n3. [ ] Third\n",
                   "plus": "Acceptance:\n+ [ ] First\n+ [ ] Second\n+ [ ] Third\n",
                   "dash to ordered": "Acceptance:\n- [ ] First\n1. [ ] Second\n2) [x] Third\n",
                   "dash to plus": "Acceptance:\n- [ ] First\n+ [ ] Second\n+ [ ] Third\n"}
        for layout, acceptance in layouts.items():
            with self.subTest(layout=layout):
                self.api.reset_mock()
                self.issue = {"body": f"Outcome: x\nOwned paths: `src/`\n{acceptance}", "comments": list(RULINGS)}
                partial = f"- Acceptance 1: {sha}\n- Acceptance 2: {sha}\n" + rulings
                code, errors = self.hand_back(sha, partial)
                self.assertEqual(code, 1)
                self.assertIn("Acceptance 3 (Third)", errors)
                self.assertNotIn("Acceptance 2 (", errors)
                self.api.assert_not_called()
                self.assertEqual(self.hand_back(sha, partial + f"- Acceptance 3: {sha}\n"), (0, ""))
                self.api.assert_called_once()

    def test_invalid_evidence_links_do_not_map_a_ruling(self):
        sha = self.commit({"src/a.py": "b"}, "work")
        mapped = "".join(f"- Acceptance {n}: {sha}\n" for n in (1, 2, 3)) + f"- Ruling 1: {sha}\n"
        for target in ("https://...", "https:///", "http://", "https://<link>", "see https://",
                       "https://github.test:bad/proof", "https://github.test:99999/proof"):
            with self.subTest(target=target):
                code, errors = self.hand_back(sha, mapped + f"- Ruling 2: {target}\n")
                self.assertEqual(code, 1)
                self.assertIn("Ruling 2 (", errors)
        self.api.assert_not_called()
        for target in ("https://github.test/team/app/issues/7#issuecomment-99", "https://github.test:8443/proof"):
            with self.subTest(target=target):
                self.api.reset_mock()
                self.assertEqual(self.hand_back(sha, mapped + f"- Ruling 2: {target}\n"), (0, ""))
                self.api.assert_called_once()

    def run_done_args(self, *cli_args):
        parser = ArgumentParser()
        done.add_parser(parser.add_subparsers())
        args = parser.parse_args(["done", *cli_args])
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            code = args.run_done(args)
        return code, errors.getvalue()

    def test_successful_pushed_handback_records_journal_marker_and_is_repeatable(self):
        sha = self.commit({"src/a.py": "b"}, "work")
        self.issue = {
            "body": BODY,
            "comments": [comment("Ruling: keep the old flag", number=11, created_at="2020-01-01T10:00:00Z")],
        }
        mapping = "".join(f"- Acceptance {n}: {sha}\n" for n in (1, 2, 3)) + f"- Ruling 1: {sha}\n"
        self.assertEqual(self.hand_back(sha, mapping), (0, ""))
        text = (self.ticket / "progress.md").read_text(encoding="utf-8")
        first = journal.last_handback(text)
        self.assertIsNotNone(first)
        self.assertEqual(first[1], sha)
        self.assertEqual(self.run_done_args("--pushed", sha), (0, ""))
        self.assertEqual((self.ticket / "progress.md").read_text(encoding="utf-8"), text)
        self.assertEqual(len(journal.handbacks(text)), 1)

    def test_failed_blocked_and_metadata_done_do_not_advance_the_handback_marker(self):
        sha = self.commit({"src/a.py": "b"}, "work")
        self.issue = {
            "body": BODY,
            "comments": [comment("Ruling: must stay required", number=11, created_at="2020-01-01T10:00:00Z")],
        }
        mapping = "".join(f"- Acceptance {n}: {sha}\n" for n in (1, 2, 3)) + f"- Ruling 1: {sha}\n"
        (self.ticket / "progress.md").write_text(f"Pushed {sha}.\n## Ruling map\n{mapping}\n", encoding="utf-8")
        (self.ticket / "pr-body.md").write_text("Title: Fix: body\n\nSummary.\n", encoding="utf-8")

        self.assertEqual(self.run_done_args("--blocked", "Waiting on: issue:9"), (0, ""))
        self.assertIsNone(journal.last_handback((self.ticket / "progress.md").read_text(encoding="utf-8")))

        self.assertEqual(self.run_done_args("--prepare-metadata"), (0, ""))
        self.assertIsNone(journal.last_handback((self.ticket / "progress.md").read_text(encoding="utf-8")))

        self.api.side_effect = TrackingError("temporary failure")
        code, errors = self.run_done_args("--pushed", sha)
        self.assertEqual(code, 1)
        self.assertIn("temporary failure", errors)
        self.assertIsNone(journal.last_handback((self.ticket / "progress.md").read_text(encoding="utf-8")))

        self.api.side_effect = None
        (self.ticket / "progress.md").write_text(
            f"Pushed {sha}.\n## Ruling map\n" + "".join(f"- Acceptance {n}: {sha}\n" for n in (1, 2, 3)),
            encoding="utf-8",
        )
        code, errors = self.run_done_args("--pushed", sha)
        self.assertEqual(code, 1)
        self.assertIn("Ruling 1 (", errors)
        self.assertIsNone(journal.last_handback((self.ticket / "progress.md").read_text(encoding="utf-8")))

    def test_after_handback_only_new_or_updated_rulings_and_all_acceptance_items_are_required(self):
        first_sha = self.commit({"src/a.py": "b"}, "first")
        second_sha = self.commit({"src/b.py": "c"}, "second")
        handback_at = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
        self.issue = {
            "body": BODY,
            "comments": [
                comment("Ruling: predates handback", number=11, created_at="2026-12-18T11:59:59Z"),
                comment("Ruling: edited after handback", number=12, created_at="2026-12-18T11:00:00Z",
                        updated_at="2026-12-18T12:00:00Z"),
                comment("Ruling: posted after handback", number=13, created_at="2026-12-18T12:00:01Z"),
            ],
        }
        base_acceptance = "".join(f"- Acceptance {n}: {first_sha}\n" for n in (1, 2, 3))
        progress = self.ticket / "progress.md"
        progress.write_text(f"Pushed {second_sha}.\n## Ruling map\n{base_acceptance}\n", encoding="utf-8")
        journal.record_handback(progress, first_sha, now=handback_at)

        code, errors = self.run_done_args("--pushed", second_sha)
        self.assertEqual(code, 1)
        self.assertNotIn("Ruling 1 (", errors)
        self.assertIn("Ruling 2 (https://github.test/team/app/issues/7#issuecomment-12: edited after handback)", errors)
        self.assertIn("Ruling 3 (https://github.test/team/app/issues/7#issuecomment-13: posted after handback)", errors)
        self.api.assert_not_called()

        # Existing prior commit and evidence link remain valid targets for post-handback rulings,
        # and a failed API call preserves the prior handback marker without advancing it.
        progress.write_text(
            f"Pushed {second_sha}.\n## Ruling map\n{base_acceptance}"
            f"- Ruling 2: {first_sha}\n"
            f"- Ruling 3: https://github.test/team/app/issues/7#issuecomment-99\n",
            encoding="utf-8",
        )
        journal.record_handback(progress, first_sha, now=handback_at)
        self.api.side_effect = TrackingError("transient write failure")
        code, errors = self.run_done_args("--pushed", second_sha)
        self.assertEqual(code, 1)
        self.assertIn("transient write failure", errors)
        self.assertEqual(journal.last_handback(progress.read_text(encoding="utf-8")),
                         (handback_at.timestamp(), first_sha))
        self.api.side_effect = None
        self.api.reset_mock()
        self.assertEqual(self.run_done_args("--pushed", second_sha), (0, ""))
        self.api.assert_called_once()
        self.assertEqual(journal.last_handback(progress.read_text(encoding="utf-8"))[1], second_sha)

        # Existing acceptance coverage is still enforced after a handback marker exists.
        self.api.reset_mock()
        progress.write_text(
            f"Pushed {second_sha}.\n## Ruling map\n- Acceptance 1: {first_sha}\n- Acceptance 3: {first_sha}\n"
            f"- Ruling 2: {first_sha}\n- Ruling 3: {second_sha}\n",
            encoding="utf-8",
        )
        journal.record_handback(progress, first_sha, now=handback_at)
        code, errors = self.run_done_args("--pushed", second_sha)
        self.assertEqual(code, 1)
        self.assertIn("Acceptance 2 (", errors)
        self.api.assert_not_called()

    def test_a_ruling_without_a_timestamp_still_requires_a_map_after_handback(self):
        first_sha = self.commit({"src/a.py": "b"}, "first")
        second_sha = self.commit({"src/b.py": "c"}, "second")
        self.issue = {"body": BODY, "comments": [comment("Ruling: no timestamp", number=11)]}
        progress = self.ticket / "progress.md"
        progress.write_text(
            f"Pushed {second_sha}.\n## Ruling map\n" + "".join(f"- Acceptance {n}: {first_sha}\n" for n in (1, 2, 3)),
            encoding="utf-8",
        )
        journal.record_handback(progress, first_sha, now=datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc))
        code, errors = self.run_done_args("--pushed", second_sha)
        self.assertEqual(code, 1)
        self.assertIn("Ruling 1 (", errors)
        self.api.assert_not_called()
