import os
import shlex
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main, review
from fleet.loop.run.actions import Project
from fleet.loop.run.briefs import worker_brief
from fleet.loop.run.inputs import TicketInfo

REPO = "example-org/example-app"
ROOT = Path("/checkouts/app")
DB = ROOT / "roadmap" / "project.sqlite3"
SHA = "a" * 40


def session_env(brief):
    """The variables a session sets from its brief's command prefix, with its own Dispatch ID filled in."""
    line = next(line for line in brief.splitlines() if "env FLEET_" in line)
    words = shlex.split(line[line.index("env FLEET_"):].split("`")[0].replace("<your Dispatch ID>", "ctx_s"))
    return dict(word.split("=", 1) for word in words[1:] if "=" in word)


class SessionEnvironmentTest(unittest.TestCase):
    def parsed(self, env, verb, module, function, *argv):
        seen = []
        with patch.dict(os.environ, env | {"ORCA_TERMINAL_HANDLE": "pane"}, clear=True), \
                patch(f"fleet.cli.{module}.{function}", lambda args, *rest: seen.append(args) or 0):
            self.assertEqual(main([*verb, *argv]), 0)
        return seen[0]

    def test_a_loop_started_coder_runs_every_session_verb_without_arguments(self):
        info = TicketInfo(7, "Title", "backend", "task/7")
        env = session_env(worker_brief(Project(REPO, ROOT, DB, "main", {}), info, restarted=False))
        self.assertEqual(env["FLEET_DISPATCH_ID"], "ctx_s")
        lease = self.parsed(env, ["lease", "update"], "lease", "update")
        self.assertEqual((lease.db, lease.issue, lease.role), (DB, 7, "coder"))
        track = self.parsed(env, ["track"], "track", "run", "--state", "Coding", "--step", "Writing")
        self.assertEqual((track.repo, track.issue, track.role), (REPO, 7, "coder"))
        self.assertEqual(self.parsed(env, ["watch"], "watch", "run", "ci", SHA).repo, REPO)
        reviewing = self.parsed(env, ["review"], "review", "run", SHA)
        self.assertEqual((reviewing.repo, reviewing.issue, reviewing.db), (REPO, 7, str(DB)))
        finish = self.parsed(env, ["finish"], "finish", "run")
        self.assertEqual((finish.repo, finish.issue), (REPO, 7))
        self.assertEqual(self.parsed(env, ["ask"], "ask", "run", "Which?").issue, 7)
        handoff = self.parsed(env, ["handoff"], "start", "guarded", "--file", "h.md")
        self.assertEqual((handoff.issue, handoff.role, handoff.dispatch, handoff.project), (7, "coder", "ctx_s", ROOT))

    def test_a_reviewer_gets_its_own_role_and_the_same_project(self):
        env = session_env(review.brief(REPO, 7, SHA, str(DB)))
        lease = self.parsed(env, ["lease", "update"], "lease", "update")
        self.assertEqual((lease.db, lease.issue, lease.role), (DB, 7, "reviewer"))
        verdict = self.parsed(env, ["verdict"], "verdict", "run", "PUSH", "--body-file", "f.md")
        self.assertEqual((verdict.repo, verdict.issue), (REPO, 7))
        handoff = self.parsed(env, ["handoff"], "start", "guarded", "--file", "h.md")
        self.assertEqual((handoff.role, handoff.project), ("reviewer", ROOT))


if __name__ == "__main__":
    unittest.main()
