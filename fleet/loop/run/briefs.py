"""Build Fleet session briefs and their lease-command prefixes."""

import re
import shlex
from pathlib import Path
from urllib.parse import urlsplit


def session_lines(repository, issue, role, database, *, remote_worktree=None, tracking_url=None):
    """Give the worker its Fleet session arguments through the brief."""
    env = ["env"]
    names = {"REPO": repository, "ISSUE": issue, "ROLE": role}
    api_url = ""
    if remote_worktree:
        env += ["-u", "FLEET_DB"]
        names["PROJECT"] = remote_worktree
        if tracking_url and urlsplit(tracking_url).hostname not in ("localhost", "127.0.0.1", "::1"):
            fallback = re.sub(r'([\\\x60"$}])', r"\\\1", tracking_url)
            api_url = f' FLEET_API_URL="${{FLEET_API_URL:-{fallback}}}"'
    else:
        database = Path(database).absolute()
        names.update(DB=database, PROJECT=database.parent.parent)
    prefix = shlex.join([*env, *(f"FLEET_{name}={value}" for name, value in names.items())]) + api_url + \
        " FLEET_DISPATCH_ID='<your Dispatch ID>'"
    return [
        *(["Set FLEET_API_TOKEN and a reachable FLEET_API_URL in the worker host's environment."]
          if remote_worktree else []),
        f"Run every fleet command as `{prefix} fleet <verb> ...`, with your Dispatch ID from Orca filled in.",
        f"Every ten minutes run: `{prefix} fleet lease update`.",
    ]


def handoff_path(root, issue, role):
    return Path(root) / "roadmap" / "tickets" / str(issue) / f"handoff-{role}.md"


def worker_brief(project, info, *, restarted, remote_worktree=None, tracking_url=None, answer=None):
    root = Path(remote_worktree) if remote_worktree else project.root
    progress = root / "roadmap" / "tickets" / str(info.issue) / "progress.md"
    lines = [
        f"/goal Implement {project.repository}#{info.issue} and merge it with green CI.",
        "Role: load the worker skill.",
        "Follow this repository's coder controls in README.md, including when to request advice.",
        f"You are the coder for {project.repository}#{info.issue}: {info.title}",
        f"Work on branch {info.branch} in this worktree.",
        *session_lines(project.repository, info.issue, "coder", project.database,
                       remote_worktree=remote_worktree, tracking_url=tracking_url),
        f"Keep your progress in {progress}.",
    ]
    if restarted:
        handoff = handoff_path(root, info.issue, "coder")
        lines.append(f"A session before you stopped: read {handoff} if it exists, then {progress}, "
                     "and continue from its next step.")
    if answer is not None:
        lines.append("It asked a question and ended before the answer came. Act on the answer below, then run "
                     "fleet track to set your card's stage and step back to the work you resume.\n\n" + answer)
    return "\n".join(lines)


def goal_first_brief(brief, dispatch, run):
    """A launched session gets no Orca preamble, so its brief names its lease identity and the loop's Run."""
    brief = brief.replace("FLEET_DISPATCH_ID='<your Dispatch ID>'", f"FLEET_DISPATCH_ID={dispatch} FLEET_RUN={run}")
    return brief.replace(", with your Dispatch ID from Orca filled in", "") + (
        "\nOrca gives this session no Dispatch: ask with fleet ask and send no orca orchestration mail.")
