"""Recover a single batch merge and finish each pinned member independently."""

from functools import partial

from fleet.finish import finish_card, finish_card_changes
from fleet.finish.owned import remove_rows
from fleet.github.batch import contains_member, remote_batch_head, verified_merge
from fleet.github.client import GitHubError
from fleet.github.landing import LandingPulls
from fleet.loop.decide.batch_run import identity, label
from fleet.loop.run._receipt import settle_merged
from fleet.loop.run.batch_admission import UNAVAILABLE
from fleet.loop.run.batch_halves import proceed
from fleet.loop.run.landing_tracking import fresh_issue
from fleet.loop.run.settlement import fresh_head
from fleet.store import StoreError


def confirm(project, store, batch):
    """Only an exact open readback permits another admission or rebuild."""
    repo = project.repository
    pulls = LandingPulls(repo, batch["branch"], project.base_branch).history()
    if len(pulls) == 1:
        [pull] = pulls
        if (identity(pull) == batch["pull"] and pull["headRefName"] == batch["branch"]
                and pull["headRefOid"] == batch["built_head"] and pull["baseRefName"] == project.base_branch):
            if pull["state"] == "OPEN" and pull["mergeCommit"] is None:
                if batch["stage"] != "merging":
                    return False
                store.update_batch(batch, stage="tested", operation=None, blockers=[])
                return True
            sha = (pull.get("mergeCommit") or {}).get("oid")
            if pull["state"] == "MERGED" and verified_merge(
                    project.root, batch, sha, fresh_head(repo, project.base_branch)):
                store.update_batch(batch, stage="merged", operation=None, blockers=[],
                                   receipts=batch["receipts"] | {"merge": sha})
                return True
    store.update_batch(batch, blockers=["Batch merge unconfirmed. Waiting for the exact merge receipt."])
    return True


def member_pull(pulls, member):
    found = [pull for pull in pulls.history() if pull["number"] == member["pull"]]
    if not found:
        raise GitHubError("member pull not visible")
    if len(found) == 1:
        [pull] = found
        if (pull["id"] == member["node"] and pull["headRefOid"] == member["head"]
                and pull["headRefName"] == member["branch"] and pull["baseRefName"] == member["base_branch"]
                and pull["state"] in ("OPEN", "CLOSED", "MERGED")):
            return pull


def save(store, batch, member, status):
    receipts = batch["receipts"]
    members = receipts.get("members", {}) | {str(member["pull"]): status}
    return store.update_batch(batch, receipts=receipts | {"members": members})


def settle(loop, project, store, batch, member, status):
    repo, issue, branch = project.repository, member["issue"], member["branch"]
    sha = batch["receipts"]["merge"]
    head = member["head"]
    remote = remote_batch_head(project.root, branch)
    if remote not in (None, head) or not contains_member(project.root, head, sha):
        return save(store, batch, member, "quarantined")
    state = store.ticket_round(repo, issue) if issue is not None else None
    if issue is not None:
        if state and (state.branch != branch or state.head_sha and state.head_sha != head):
            return save(store, batch, member, "quarantined")
        if store.pending_control(issue) or any(lease.issue == issue for lease in store.list_leases()):
            return batch
        if state and (state.blocked or state.state not in ("push", "landing") or not state.head_sha
                      or not store.owns_member(state, member["pull"])):
            return batch
    if status != "cleanup":
        pulls = LandingPulls(repo, branch, project.base_branch)
        pull = member_pull(pulls, member)
        if not pull:
            return save(store, batch, member, "quarantined")
        if pull["state"] == "OPEN" and remote != head:
            return batch
        if issue is not None and not state and fresh_issue(loop.tracking, repo, issue)["state"] != "closed":
            return batch
        if issue is None and not store.unowned_pull(member):
            return save(store, batch, member, "quarantined")
        if store.landing_batch() != batch:
            return
        if pull["state"] == "OPEN":
            pulls.close("pulls", member["pull"])
            closed = member_pull(pulls, member)
            if not closed or closed["state"] == "OPEN":
                raise GitHubError("member closure unconfirmed")
        if issue is None:
            return save(store, batch, member, "done")
        row = fresh_issue(loop.tracking, repo, issue)
        if state and row["state"] == "open":
            pulls.close("issues", issue)
            row = fresh_issue(loop.tracking, repo, issue)
        if row["state"] != "closed" or not row.get("card"):
            raise GitHubError("ticket closure unconfirmed")
        finish_card(partial(loop.tracking.write_card, repo, issue), row["card"])
        row = fresh_issue(loop.tracking, repo, issue)
        if row["state"] != "closed" or any(finish_card_changes(row.get("card"))):
            raise GitHubError("ticket card unconfirmed")
        with store._transaction(immediate=True):
            if store.landing_batch() != batch or store.ticket_round(repo, issue) != state:
                return batch
            if state and (not store.owns_member(state, member["pull"])
                          or not settle_merged(store, state, batch["pull"])):
                return batch
            batch = save(store, batch, member, "cleanup")
    if (not batch or store.landing_batch() != batch or store.ticket_round(repo, issue) or store.pending_control(issue)
            or any(lease.issue == issue for lease in store.list_leases())):
        return batch
    results = remove_rows(project, issue, lambda row: (branch, head), loop.orcas, loop._down(), act=True, exact=True)
    if any(failed for _, failed in results) or store.owned(issue):
        return batch
    return save(store, batch, member, "done")


def reconcile(loop, project, store, batch, config):
    tip = fresh_head(project.repository, project.base_branch)
    if not verified_merge(project.root, batch, batch["receipts"]["merge"], tip):
        return store.update_batch(batch, blockers=["Batch merge ancestry unconfirmed."])
    blockers = []
    for member in batch["members"]:
        key = str(member["pull"])
        status = batch["receipts"].get("members", {}).get(key)
        if status not in ("done", "quarantined"):
            try:
                batch = settle(loop, project, store, batch, member, status)
                if not batch:
                    return
                status = batch["receipts"].get("members", {}).get(key)
            except (*UNAVAILABLE, StoreError):
                batch = store.landing_batch(batch["generation"])
                if not batch or batch != store.landing_batch():
                    return
        if status != "done":
            blockers.append(f"{label(member)}: {status or 'settlement'} pending")
    if blockers:
        store.update_batch(batch, blockers=blockers)
    else:
        proceed(loop, project, store, batch)
