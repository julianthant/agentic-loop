from pathlib import Path


def session_lines():
    return ["Run `fleet` commands directly. Fleet supplies the lease environment for this terminal."]


def handoff_path(root, issue, role):
    return Path(root) / "roadmap" / "tickets" / str(issue) / f"handoff-{role}.md"


def worker_brief(project, info, *, restarted, remote_worktree=None, answer=None):
    root = Path(remote_worktree) if remote_worktree else project.root
    progress = root / "roadmap" / "tickets" / str(info.issue) / "progress.md"
    lines = [
        f"/goal Implement {project.repository}#{info.issue} and merge it with green CI.",
        "Role: load the worker skill.",
        "Follow this repository's coder controls in README.md, including when to request advice.",
        f"You are the coder for {project.repository}#{info.issue}: {info.title}",
        f"Work on branch {info.branch} in this worktree.",
        *session_lines(),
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


def goal_first_brief(brief):
    return brief + "\nUse fleet ask for decisions and send no Orca orchestration mail."
