from fleet.github.landing import LandingPulls
from fleet.loop.decide import approval
from fleet.loop.run import batch_admission, gate_proof, landing, landing_tracking, metadata, rounds
from fleet.loop.run.gates import gate_record, gate_round_notes, handed_back_at

INELIGIBLE = ("the ticket does not qualify for a batch. Check its Gate, Kind and Owned paths lines, task CI, "
              "PR metadata and PUSH verdict on the current head")


def prepare(loop, project, state, store, row, info, git):
    repo, issue = state.key
    pulls = LandingPulls(repo, state.branch, project.base_branch)
    pull = pulls.find()
    landing_tracking.check_group(loop.tracking, repo, row, pull, store)
    title, body = landing.landing_metadata(loop, project, state, None, info.plan)
    if metadata.configured(project) is None:
        raise landing.LandingWait(f"{metadata.UNMATCHED}. Restore it before the pull request is prepared")
    number = (pull or pulls.create(title, body))["number"]
    store.record_owned(issue, "pr", "", str(number))
    loop.orcas[state.host].link_pr(state.worktree, number)
    if not pull or pull["headRefOid"] != state.head_sha:
        return
    if (pull["title"], pull["body"]) != (title, body):
        pulls.rewrite(number, title, body)
        return
    if store.landing_batch():
        return
    comments = row.get("comments") or []
    if reason := gate_proof.pending(project, git, info.gate, row, state.head_sha):
        if handed_back_at(state) is not None:
            raise landing.LandingWait(reason)
        store.settle_landing(state, "landing_retry", notes=gate_round_notes(state, info.gate),
                             failure=gate_record(info.gate, None, metadata.correction(state)))
        return
    base = landing.base_head(project)
    git.fetch_base(base)
    paths = metadata.configuration(project).get("operator_approval_paths", [])
    if not git.approved(git.checked("merge-base", base, state.head_sha), state.head_sha, paths,
                        approval.approvals(comments)):
        raise landing.LandingWait(approval.WAIT)
    if state.blocked:
        store.hold_round(state, None, replace=state.blocked)
    elif (loop.clock() - state.updated_at > rounds.IDLE_ROUND_SECONDS
            and not batch_admission.inspect(loop, project, store, base, state)):
        raise landing.LandingWait(INELIGIBLE)
