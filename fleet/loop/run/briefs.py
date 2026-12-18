import json
import re
import shlex
from pathlib import Path

from fleet import journal
from fleet.loop.run.followups import changed_at, follow_up_brief, is_read_only
from fleet.loop.run.gates import is_gate_round
from fleet.loop.run.parked_wait import clocked
from fleet.loop.run.resume import UNREADABLE, read_state, resume_lines, status_lines
from fleet.orca import OrcaError


def ticket_lines(plan):
    if not plan:
        return []
    numbers = ", ".join(f"#{number}" for number in plan["issues"])
    scope = f" under feature #{plan['feature']}" if plan["feature"] is not None else ""
    return [f"One ticket and one PR{scope}. Read every issue and its rulings via Fleet tracking.",
            f"Cover all acceptance items for {numbers}. Use only #{plan['issues'][0]} for lease commands and progress.",
            "Number acceptance items and rulings consecutively in child order. Post evidence on its own issue.",
            f"Use the assigned branch {plan['branch']} for the whole ticket."]


def session_lines():
    return [
        "Run `fleet` commands directly. Fleet supplies the lease environment for this terminal.",
        "Run task tests, typecheck and lint in GitHub task CI only.",
    ]


def handoff_path(root, issue, role):
    return Path(root) / "roadmap" / "tickets" / str(issue) / f"handoff-{role}.md"


def progress_path(root, issue):
    return Path(root) / "roadmap" / "tickets" / str(issue) / "progress.md"


def ruling_lines(progress, comments, *, orca=None):
    rulings = [(changed_at(row), row["body"]) for row in journal.trusted_rulings(comments)]
    if not rulings:
        return []
    since = progress_mtime(progress, orca)
    bodies = [body for posted, body in sorted(rulings, key=lambda ruling: ruling[0]) if posted > since]
    if not bodies:
        return []
    return ["Read these rulings before reading progress.md. A newer ruling overrides progress.md.", *bodies]


def progress_mtime(progress, orca):
    if orca is not None:
        script = ("from pathlib import Path\nimport sys\n"
                  "try:\n    print(Path(sys.argv[1]).stat().st_mtime)\n"
                  "except FileNotFoundError:\n    print(0)")
        code, output = orca.terminal_output(["python3", "-c", script, str(progress)], timeout=15)
        if code:
            raise OrcaError("The remote worker's progress.md timestamp could not be read")
        return float(output)
    try:
        return progress.stat().st_mtime
    except FileNotFoundError:
        return 0


def metadata_steps(project, info, body):
    from fleet.loop.run.metadata import configuration

    steps = ["Correct pr-body.md."]
    if command := configuration(project).get("metadata_check", "").strip():
        values = {"pr_body": str(body), "branch": info.branch, "base": project.base_branch, "issue": str(info.issue)}
        command = re.sub(r"{(pr_body|branch|base|issue)}", lambda match: shlex.quote(values[match[1]]), command)
        steps.append(f"Before preparing metadata, run `{command}`.")
    steps.append("Run fleet done --prepare-metadata. After confirmation, push one empty commit with no tree changes, "
                 "record its full SHA in progress.md and run fleet done --pushed <new sha>.")
    return "\n".join(steps)


def worker_brief(project, info, *, restarted, remote_worktree=None, answers=(), round_head=None, orca=None,
                 worktree=None, state=None):
    root = Path(remote_worktree) if remote_worktree else project.root
    progress = progress_path(root, info.issue)
    target = f"{project.repository}#{info.issue}"
    follow_up_goal, limits = follow_up_brief(project, info, target)
    goal = follow_up_goal or f"Implement {target} and hand off the pushed head with fleet done."
    read_only = is_read_only(project, info)
    same_head = round_head and round_head[1] == "gate"
    if round_head and not read_only:
        work = {"metadata": "Correct the PR body for", "review": "Address the review findings for", "landing": "Resolve landing for",
                "ci": "Fix task CI for", "gate": "Prove the landing gate for"}[round_head[1]]
        goal = (f"{work} {target} on its pushed head and hand back with fleet done." if same_head
                else f"{work} {target} and hand off the pushed fix with fleet done.")
    override_rulings = ruling_lines(progress, info.comments, orca=orca)
    local_worktree = worktree or remote_worktree
    brief_state = state
    if restarted and brief_state is None:
        try:
            brief_state = read_state(progress, local_worktree, project.base_branch, orca=orca)
        except UNREADABLE:
            brief_state = {}
    elif not restarted and brief_state is None and orca is not None:
        brief_state = {}
    lines = [
        goal,
        "Role: load the worker skill.",
        "Follow this repository's coder controls in README.md, including when to request advice.",
        f"You are the coder for {project.repository}#{info.issue}: {info.title}",
        f"Work on branch {info.branch} in this worktree.",
        *ticket_lines(info.plan),
        *session_lines(),
        *override_rulings,
        *status_lines(info, state=brief_state, progress=None if orca is not None else progress,
                      worktree=None if orca is not None else local_worktree),
        *(resume_lines(progress, local_worktree, project.base_branch, orca=orca, state=brief_state)
          if restarted else ()),
        f"Keep your progress in {progress}.",
    ]
    if restarted:
        handoff = handoff_path(root, info.issue, "coder")
        lines.append(f"A session before you stopped: read {handoff} if it exists, then {progress}, "
                     "and continue from its next step.")
    lines += limits
    if not read_only:
        lines += handback_lines(project, info, progress, round_head, same_head)
    if answers:
        lines.append("It asked the orchestrator and ended before the answer came. Act on the answers below in order"
                     f"{', within the read-only limits above' if read_only else ''}, "
                     "then run fleet track to set your card's stage and step back to the work you resume.")
        lines += [f"\nAnswer {number}:\n{answer}" for number, answer in enumerate(answers, 1)]
    return "\n".join(lines)


def handback_lines(project, info, progress, round_head, same_head):
    draft = f"Keep the pull request body in {progress.with_name('pr-body.md')}. "
    if plan := info.plan:
        draft += ("Use Conventional Commits ending in the relevant child number. Examples\n"
                  + "\n".join(plan["commits"]) + "\nStart the draft with this template and keep project requirements.\n"
                  + f"Title: {plan['pr_title']}\n\n{plan['pr_body']}")
    else:
        draft += ("Its first line is `Title: <Area>: <what the operator gets>`; the loop sets the PR title from it "
                  "and holds landing without it.")
    return (
        draft,
        ("The head is already pushed: do not commit or push. Record its full SHA in progress.md, then run "
         "fleet done --pushed <sha> with that same SHA.") if same_head else
        metadata_steps(project, info, progress.with_name("pr-body.md")) if round_head and round_head[1] == "metadata" else
        "After pushing, record the full SHA in progress.md. If task CI only runs for pull requests, make sure "
        "there is a draft PR targeting the configured base without closing keywords. Then run fleet done --pushed <sha>.",
        "The loop owns CI, review, landing and cleanup after that handoff.",
    )


def launch_prompt(agent, brief):
    opening = "/goal " if agent == "grok" else ""
    return opening + brief + "\nUse fleet ask for decisions and send no Orca orchestration mail."


def ui_review_lines(kind):
    if kind.casefold() != "ui":
        return []
    return ["This is a UI ticket: also load the ui-review skill.",
            "Judge the interface as rendered, not only the diff. Render it with this repository's own preview or "
            "screenshot instructions, read-only.",
            "Judge each scope and design decision the coder recorded on the issue and in the ticket's progress.md."]


def reviewer_brief(repo, number, commit, plan=None, *, kind="backend"):
    return "\n".join([
        f"Review {repo}#{number} at {commit} and deliver the verdict.",
        "Role: load the reviewer skill.",
        *ui_review_lines(kind),
        f"You are the reviewer for {repo}#{number} at commit {commit}, in its coder's worktree. Edit nothing.",
        *session_lines(),
        *ticket_lines(plan),
        "Finish with one command, which records the verdict for the loop to publish and ends your work: "
        "fleet verdict PUSH|FIX --body-file <findings file>",
    ])


def from_review(state):
    return state.state == "fix" or state.state == "coding" and state.source == "review"


def round_notes(state, progress):
    if landing_round(state) or clocked(state):
        return f"\n\nProgress from the previous round:\n{progress}\n\n{state.notes}"
    cause = (f"Review FIX on {state.head_sha}. Address each finding below."
             if from_review(state) else f"Task CI failed on {state.head_sha}.")
    return f"\n\nProgress from the previous round:\n{progress}\n\n{cause}\n{state.notes}"


def landing_round(state):
    return state.state == "landing_retry" or state.state == "coding" and state.source in ("landing", "gate")


def round_brief(orca, project, info, state, *, remote, resumed=False):
    path = state.worktree
    source = "gate" if is_gate_round(state) else "landing" if landing_round(state) else "review" if from_review(state) else "ci"
    if source == "landing" and state.failure and json.loads(state.failure).get("metadata"):
        source = "metadata"
    progress = progress_path(path if remote else project.root, info.issue)
    remote_state = None
    if remote and not resumed:
        try:
            remote_state = read_state(progress, path, project.base_branch, orca=orca)
        except UNREADABLE:
            remote_state = None
    brief = worker_brief(project, info, restarted=not resumed, remote_worktree=path if remote else None, worktree=path,
                         state=remote_state if remote_state is not None or not remote or resumed else {},
                         round_head=(state.head_sha, source) if state.head_sha else None,
                         orca=orca if remote else None)
    if not state.notes or is_read_only(project, info):
        return brief
    if remote_state is not None and remote_state.get("progress") is not None:
        contents = remote_state["progress"]
    elif remote:
        code, contents = orca.terminal_output(["cat", "--", str(progress)], timeout=15)
        if code:
            raise OrcaError("The remote worker's progress.md could not be read")
    else:
        contents = progress.read_text(encoding="utf-8")
    return brief + round_notes(state, contents)
