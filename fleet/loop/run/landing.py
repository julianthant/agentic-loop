import re
from pathlib import Path

from fleet.config.project import load_project
from fleet.finish import merged
from fleet.github.landing import LandingGit, LandingPulls
from fleet.loop.decide import held_or_nonwork
from fleet.loop.escalation import RED, timestamp, trusted
from fleet.loop.run import parking, rounds
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.briefs import progress_path
from fleet.loop.run.closed import finish_closed
from fleet.loop.run.custody import stop_confirmed
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.settlement import fresh_head
from fleet.store import open_project
from fleet.store.tickets import moved

LANDING_STATES = frozenset({"push", "landing", "landing_check"})
GATE_PENDING = "gate pending: "
EDIT_RECHECK_SECONDS = 120
SAFE_GITHUB_REASONS = frozenset({
    "landing requires the ticket's configured task branch",
    "landing worktree does not match the ticket branch",
    "landing worktree has local changes",
    "landing base moved during fetch",
    "landing worktree moved before conflict routing",
    "landing worktree changed during merge preparation",
    "landing merge does not match the previewed tree or ancestry",
    "landing worktree contains an unexpected commit",
    "landing push no longer matches the prepared worktree",
    "incomplete pull request search for the ticket branch",
    "ticket branch has a pull request targeting a different base or more than one pull request",
    "the ticket pull request already has auto-merge enabled",
    "GitHub did not confirm the ticket draft",
    "pull request head changed before enabling landing",
})
SAFE_FAILURE_PREFIX = re.compile(
    r"^(could not preview the landing merge|could not read required checks|could not (?:ready|merge) PR #[0-9]+):"
)


class LandingWait(TrackingError):
    pass


def job_key(state):
    return (state.repository, "round " + state.state, state.issue, state.head_sha, state.dispatch)


def host_unavailable(loop, project, state, down):
    return state.host not in project.hosts or state.host not in loop.orcas or state.host in down


def decision_reason(error, state):
    kind, _, detail = error.partition(": ")
    if kind == "LandingWait":
        return detail
    if kind == "GitHubError":
        if detail in SAFE_GITHUB_REASONS:
            return detail
        if failure := SAFE_FAILURE_PREFIX.match(detail):
            return failure[1]
        if command := re.match(r"git ([a-z-]+) failed:", detail):
            verb = "merge" if command[1] == "-c" else command[1]
            return f"git {verb} failed during landing"
        return "GitHub did not complete a landing request"
    if kind == "TrackingError":
        return "tracking did not supply fresh landing information"
    if kind == "OrcaError":
        return "the remote worktree operation failed during landing"
    return f"landing could not advance from {state} ({kind})"


def flags(loop, project, pending):
    down = loop._down()
    found = []
    for state in pending:
        if state.state not in LANDING_STATES or state.blocked:
            continue
        if host_unavailable(loop, project, state, down):
            reason = "the landing worktree host is unavailable"
        elif error := loop.jobs.error(job_key(state)):
            reason = decision_reason(error, state.state)
        else:
            continue
        found.append({"repository": state.repository, "issue": state.issue, "tier": state.tier,
                      "condition": "landing", "at": state.updated_at, "reason": reason})
    return found


def gate_pending(gate, comments, head):
    if not gate:
        return None
    name = re.escape(gate).replace(r"\ ", "[ -]")
    gate_label = rf"(?:{name} )?gate"
    target = r"(?:[\w-]+ head |head |commit )?([0-9a-f]{7,40})"
    ending = r"(?: \([^()]*\))?(?:\.|:?$)"
    clear = re.compile(
        rf"(?:the )?{gate_label} cleared(?: (?:for|at|on)|:)? {target}"
        rf"(?:(?: and|[.;,]) carries to {target})?{ending}",
        re.IGNORECASE,
    )
    carry = re.compile(rf"(?:the )?cleared {gate_label} carries to {target}{ending}", re.IGNORECASE)
    saw_clearance = False
    for comment in trusted(comments):
        if not comment["body"].startswith("Ruling:"):
            continue
        lines = comment["body"].removeprefix("Ruling:").replace("**", "").replace("`", "").splitlines()
        for line in lines:
            line = line.strip()
            match = clear.match(line)
            if match:
                saw_clearance = True
            elif saw_clearance:
                match = carry.match(line)
            if match and any(sha and head.startswith(sha.lower()) for sha in match.groups()):
                return None
    return f"{GATE_PENDING}{gate} (head {head[:10]})"


def update_gate(store, state, row, gate):
    reason = gate_pending(gate, row.get("comments") or [], state.head_sha)
    if reason == state.blocked:
        return state
    store.hold_round(state, reason, replace=state.blocked)
    return store.ticket_round(*state.key)


def advance(loop, project, state):
    repo, issue = state.key
    with advisor_lock(repo, issue), open_project(project.database) as store:
        if not store.match_unleased_round(state):
            return
        row = loop.tracking.fresh_issue(repo, issue)
        if state.state == "landing" and finish_merged(loop, project, state, store, row):
            return
        ticket, info = read_ticket(row, loop.machine["tiers"])
        if not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers:
            return
        if info.branch != state.branch:
            raise LandingWait("the ticket branch no longer matches the reviewed round")
        orca = loop.orcas[state.host]
        if not parking.owns_round(store, state) and not stop_confirmed(
                orca, loop.accounts, state.dispatch, state.terminal):
            raise LandingWait("waiting for the outgoing worker to stop before landing")
        observed = fresh_head(repo, state.branch)
        if observed is None:
            raise LandingWait("no fresh task branch head for landing")
        if observed != state.head_sha and not (state.state == "landing" and observed == state.reviewed_sha):
            store.hold_round(state, moved(state, observed), replace=state.blocked)
            return
        git = LandingGit(orca, state.worktree, state.branch, project.base_branch)
        pulls = LandingPulls(repo, state.branch, project.base_branch)
        if state.state == "push":
            state = update_gate(store, state, row, info.gate)
            if state.blocked:
                return
            base = state.landing_base if state.reviewed_sha == state.head_sha else None
            if base is None or git.checked("rev-parse", "HEAD") == state.head_sha:
                current_base = base_head(project)
                if current_base != base and not store.enter_landing(state, "push", base=current_base):
                    return
                state = store.ticket_round(repo, issue)
                base = current_base
            head, paths = prepare_push(git, state.head_sha, base)
            if paths:
                notes = "\n".join((f"Merge base {base} into the task branch and resolve:", *paths))
                store.enter_landing(state, "landing_retry", base=base, notes=notes)
            else:
                store.enter_landing(state, "landing", head=head, base=base)
        elif state.state == "landing_check":
            allowed = configuration(project).get("landing_allow_paths", [])
            carried = git.equivalent(state.reviewed_sha, state.landing_base, state.head_sha, allowed)
            store.settle_landing(state, "landing" if carried else "ci_pending")
        else:
            check_landing(loop, project, state, store, git, pulls, observed, row, info)


def prepare_push(git, reviewed, base):
    if not git.checked("status", "--porcelain", "--ignore-submodules=none"):
        return git.prepare(reviewed, base)
    root = git.checked("rev-parse", "--show-toplevel")
    same_root = Path(root).resolve() == Path(git.path).resolve() if git.local else root == git.path
    if not same_root or git.checked("symbolic-ref", "HEAD") != f"refs/heads/{git.branch}":
        raise LandingWait("landing worktree does not match the ticket branch")
    if git.checked("rev-parse", "HEAD") != reviewed:
        raise LandingWait("landing worktree moved before conflict routing")
    git.fetch_base(base)
    _, paths = git.merge_tree(reviewed, base)
    if not paths:
        raise LandingWait("landing worktree has local changes")
    return None, paths


def finish_merged(loop, project, state, store, row):
    repo, issue = state.key
    numbers = {resource.identity for resource in store.owned(issue) if resource.kind == "pr"}
    if not numbers:
        return False
    for number, pull in loop.tracking.pulls(repo).items():
        if str(number) not in numbers or not merged(pull):
            continue
        head, base = pull.get("head") or {}, pull.get("base") or {}
        if ((head.get("ref"), head.get("sha"), base.get("ref")) != (state.branch, state.head_sha, project.base_branch)
                or ((head.get("repo") or {}).get("full_name") or "").casefold() != repo.casefold()):
            store.hold_round(state, "A recorded PR merged on a different head or base. Inspect before cleaning up.",
                             replace=state.blocked)
        else:
            finish_closed(project, row, pull, loop.tracking, loop.orcas, loop._down(), set(project.hosts), loop.log,
                          owned=True, owned_worktrees=True)
            if parked := store.parked_coder(issue):
                if not any(resource.kind == "terminal" and resource.identity == parked.session.terminal
                           for resource in store.owned(issue)):
                    store.forget_parked_coder(parked)
            store.forget_ticket_round(repo, issue)
        return True
    return False


def configuration(project):
    return load_project(project.root) if (project.root / "fleet.toml").is_file() else {}


def base_head(project):
    head = fresh_head(project.repository, project.base_branch)
    if not head:
        raise LandingWait("no fresh base branch head for landing")
    return head


def check_landing(loop, project, state, store, git, pulls, observed, row, info):
    repo, issue = state.key
    pull = pulls.find()
    if pull:
        store.record_owned(issue, "pr", "", str(pull["number"]))
        if pull["headRefOid"] != observed or pull["autoMergeRequest"]:
            return
    state = update_gate(store, state, row, info.gate)
    title, body = landing_metadata(loop, project, state, pull, info.title)
    changed = pull and (pull["title"], pull["body"]) != (title, body)
    if pull and (changed or state.blocked or observed != state.head_sha):
        pulls.draft(pull)
        pull = {**pull, "isDraft": True}
    if changed:
        pulls.rewrite(pull["number"], title, body)
    if pull is None:
        store.record_owned(issue, "pr", "", str(pulls.create(title, body)))
    if observed != state.head_sha:
        git.push(observed, state.head_sha)
    if pull is None or changed or observed != state.head_sha:
        return
    number = pull["number"]
    workflow = loop.tracking.task_workflow(repo)
    sample = latest_landing_run(loop.tracking, state, workflow)
    if not sample or sample.get("status") != "completed":
        pulls.draft(pull)
        return
    conclusion = sample.get("conclusion")
    if conclusion in RED:
        pulls.draft(pull)
        jobs = loop.tracking.jobs(repo, sample["id"])
        if any(job.get("status") != "completed" for job in jobs):
            return
        failed = [job for job in jobs if job.get("conclusion") not in ("success", "neutral", "skipped")]
        if failed and all(job.get("name") == rounds.METADATA_CHECK and job.get("conclusion") in RED for job in failed):
            _, checks = pulls.required_checks(pull)
            if sample != latest_landing_run(loop.tracking, state, workflow):
                return
            stale = [metadata_stale(project, pull, sample, job.get("started_at")) for job in failed]
            other = [row for row in checks if row["bucket"] in ("fail", "cancel")
                     and (row["name"], row["bucket"]) != (rounds.METADATA_CHECK, "fail")]
            if not other:
                if all(stale):
                    recheck_metadata(loop, project, state, pulls, pull, {sample["id"]: sample}, [job.get("id") for job in failed])
                    raise LandingWait("waiting for a fresh PR metadata result on the landing head")
                raise LandingWait("PR metadata failed on the landing head after the PR edit")
            retry_required_checks(store, state, project.base_branch, number, other)
            return
        if rounds.stale_run(state, sample):
            return
        notes = rounds.failed_jobs(loop.tracking, repo, state.head_sha, sample)
        if sample == latest_landing_run(loop.tracking, state, workflow):
            failure = rounds.failure_record(state, project.base_branch, [number],
                                            run=[sample["id"], sample.get("run_attempt")])
            store.settle_landing(state, "landing_retry", notes=f"Landing CI failed on {state.head_sha}.\n{notes}",
                                 failure=failure)
    elif conclusion == "success":
        if base_head(project) != state.landing_base:
            pulls.draft(pull)
            store.settle_landing(state, "push")
        else:
            pending, checks = pulls.required_checks(pull)
            runs = {run["id"]: run for run in loop.tracking.commit_runs(repo, state.head_sha).values()}
            current = pulls.find()
            if (not current or (current["number"], current["headRefOid"]) != (number, state.head_sha)
                    or (current["title"], current["body"]) != (title, body)):
                return
            red = [row for row in checks if row["bucket"] in ("fail", "cancel")]
            if red:
                pulls.draft(current)
                if all(row["name"] == rounds.METADATA_CHECK and row["bucket"] == "fail" for row in red):
                    if all(row_stale(project, current, runs, row) for row in red):
                        recheck_metadata(loop, project, state, pulls, current, runs, [check_job(row) for row in red])
                    return
                admitted = rounds.admitted_failure(state)
                retry_required_checks(store, state, project.base_branch, number,
                                      [row for row in red if not rounds.stale_check(admitted, row)])
                return
            if pending or state.blocked:
                return
            if any(row_stale(project, current, runs, row) for row in checks if row["name"] == rounds.METADATA_CHECK):
                recheck_metadata(loop, project, state, pulls, current, runs,
                                 [check_job(row) for row in checks if row["name"] == rounds.METADATA_CHECK])
                return
            if sample != latest_landing_run(loop.tracking, state, workflow):
                return
            fresh = loop.tracking.fresh_issue(repo, issue)
            ticket, info = read_ticket(fresh, loop.machine["tiers"])
            if (ticket.open and not held_or_nonwork(ticket) and not ticket.open_blockers and info.branch == state.branch
                    and not update_gate(store, state, fresh, info.gate).blocked):
                pulls.enable(current, state.head_sha)
    else:
        pulls.draft(pull)
        store.settle_landing(state, "landing", blocked=f"Landing CI ended with {conclusion or 'no conclusion'}.")


def check_ids(row):
    found = re.search(r"/actions/runs/([0-9]+)/job/([0-9]+)", row.get("link") or "")
    return (int(found[1]), found[2]) if found else (None, None)


def check_job(row):
    return check_ids(row)[1]


def metadata_source(project):
    return configuration(project).get("metadata_source", "event")


def metadata_stale(project, pull, run, started):
    created = timestamp(run.get("created_at")) if metadata_source(project) == "event" else timestamp(started)
    edited = timestamp(pull.get("lastEditedAt"))
    return bool(edited) and created <= edited


def row_stale(project, pull, runs, row):
    return metadata_stale(project, pull, runs.get(check_ids(row)[0]) or {}, row.get("startedAt"))


def recheck_metadata(loop, project, state, pulls, pull, runs, jobs):
    runs = runs.values() if isinstance(runs, dict) else [runs]
    edited = timestamp(pull.get("lastEditedAt"))
    if loop.clock() - edited < EDIT_RECHECK_SECONDS:
        return
    if any(run.get("status") != "completed" and timestamp(run.get("created_at")) > edited for run in runs):
        return
    key = (pulls.repo, pull["number"], state.head_sha)
    asked = loop._metadata_requests.get(key)
    if metadata_source(project) == "event":
        if asked is None:
            loop._metadata_requests[key] = loop.clock()
            pulls.touch(pull["number"], pull["title"], pull["body"])
        return
    if asked is not None and loop.clock() - asked < EDIT_RECHECK_SECONDS:
        return
    if not configuration(project).get("allow_ci_rerun", True) or not all(jobs):
        raise LandingWait("PR metadata is stale and Fleet cannot rerun it for this project")
    loop._metadata_requests[key] = loop.clock()
    for job in jobs:
        pulls.github.rerun_job(pulls.repo, job)


def retry_required_checks(store, state, base, number, failed):
    notes = "\n".join((f"Required checks failed on {state.head_sha}.",
                       *(f"{row['name']} {row.get('link') or ''}".rstrip() for row in failed)))
    evidence = [[row["name"], row["bucket"] == "fail", row.get("completedAt")] for row in failed]
    failure = rounds.failure_record(state, base, [number], checks=evidence)
    store.settle_landing(state, "landing_retry", notes=notes, failure=failure)


def latest_landing_run(tracking, state, workflow):
    return rounds.latest_run(tracking.commit_runs(state.repository, state.head_sha).values(), state, workflow)


def landing_metadata(loop, project, state, pull, issue_title):
    title = pull["title"] if pull else issue_title
    if pull and rounds.admitted_failure(state):
        body = pull["body"].strip()
    else:
        path = progress_path(project.root, state.issue).with_name("pr-body.md")
        body = pull_body(loop, project, state, path).strip()
        first, _, rest = body.partition("\n")
        if first.startswith("Title: ") and first[7:].strip():
            title, body = first[7:].strip(), rest.strip()
    closing = f"Closes #{state.issue}"
    if not re.search(rf"(?m)^{closing}[ \t]*\r?$", body):
        body = f"{closing}\n\n{body}".rstrip()
    return title, body


def pull_body(loop, project, state, path):
    if state.host == loop.local_host:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError as error:
            raise LandingWait("the landing pr-body.md is missing") from error
        except (OSError, UnicodeError) as error:
            raise LandingWait("the landing pr-body.md could not be read") from error
    remote = Path(state.worktree) / path.relative_to(project.root)
    code, body = loop.orcas[state.host].terminal_output(["cat", "--", str(remote)], timeout=15)
    if code:
        raise LandingWait("the remote landing pr-body.md could not be read")
    return body
