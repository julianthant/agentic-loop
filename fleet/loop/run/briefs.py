from pathlib import Path


def session_lines():
    return ["Run `fleet` commands directly. Fleet supplies the lease environment for this terminal."]


def handoff_path(root, issue, role):
    return Path(root) / "roadmap" / "tickets" / str(issue) / f"handoff-{role}.md"


def progress_path(root, issue):
    return Path(root) / "roadmap" / "tickets" / str(issue) / "progress.md"


def worker_brief(project, info, *, restarted, remote_worktree=None, answers=(), round_head=None):
    root = Path(remote_worktree) if remote_worktree else project.root
    progress = progress_path(root, info.issue)
    target = f"{project.repository}#{info.issue}"
    goal = (f"Fix task CI for {target} and hand off the pushed fix with fleet done." if round_head
            else f"Implement {target} and merge it with green CI.")
    lines = [
        f"/goal {goal}",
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
    if round_head:
        lines.append("After pushing your fix, record its full SHA in progress.md and run fleet done --pushed <sha>.")
    if answers:
        lines.append("It asked the orchestrator and ended before the answer came. Act on the answers below in order, "
                     "then run fleet track to set your card's stage and step back to the work you resume.")
        lines += [f"\nAnswer {number}:\n{answer}" for number, answer in enumerate(answers, 1)]
    return "\n".join(lines)


def goal_first_brief(brief):
    return brief + "\nUse fleet ask for decisions and send no Orca orchestration mail."
