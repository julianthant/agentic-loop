import json
from contextlib import nullcontext
from dataclasses import asdict, fields
from pathlib import PurePosixPath
from time import time

from fleet.github.client import GitHub, GitHubError
from fleet.github.landing import LandingPulls
from fleet.github.tickets import task_branch_problem
from fleet.loop.escalation import RED, timestamp
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.ownership import close_blocked
from fleet.loop.run.rounds import METADATA_CHECK, latest_run, metadata_failed_at
from fleet.store import (AuthorMismatch, LeaseExists, LeaseNotFound, LeaseSession, SessionMismatch, open_project, stage_reviewed_head,
                         seats, valid_route, validate_lease_event, write_head_author)
from fleet.store.authors import COMMIT
from fleet.store.events import checked
from fleet.store.tickets import RoundConflict
from fleet.tracking.poller.deadline import Deadline

from .ci_errors import PASSED
from .state import APIError, stable_lease

SESSION_FIELDS = {field.name for field in fields(LeaseSession)}
OWNER_FIELDS = {"dispatch", "terminal"}
OPERATIONS = {
    "open": {"stage", "session"},
    "update": OWNER_FIELDS,
    "environment": OWNER_FIELDS,
    "publication": OWNER_FIELDS | {"request"},
    "prompted": OWNER_FIELDS,
    "stage": OWNER_FIELDS | {"stage"},
    "replace": OWNER_FIELDS | {"session"},
    "restart": OWNER_FIELDS | {"previously"},
    "escalate": OWNER_FIELDS | {"number", "reason"},
    "promote": OWNER_FIELDS | {"number", "reason", "session"},
    "delete": OWNER_FIELDS,
    "ask": OWNER_FIELDS | {"question"},
    "asked": OWNER_FIELDS | {"question", "sent"},
    "done": OWNER_FIELDS | {"branch", "worktree"},
    "verdict_receipt": OWNER_FIELDS,
    "verdict": OWNER_FIELDS | {"verdict", "findings", "log"},
}
FINDINGS_LIMIT = 65536
PENDING_QUESTION = "ask:"
LOGGED = {"open", "replace", "promote", "delete", "verdict"}
RECHECK_SECONDS = 8


def lease_arguments(body):
    action, role = body.get("action"), body.get("role")
    if not isinstance(action, str) or action not in OPERATIONS or role not in ("coder", "reviewer", "advisor"):
        raise APIError(400, "Expected a lease action and a coder, reviewer or advisor role")
    required = {"action", "role"} | OPERATIONS[action]
    optional = {"commit"} if action in {"open", "stage"} else {"event"} if action == "update" else set()
    if action == "done":
        optional = {"pushed", "blocked"}
    if role == "reviewer" and action in {"open", "stage"}:
        optional.add("author_route")
    if role == "reviewer" and action == "replace":
        optional |= {"stage", "commit", "author_route", "previously"}
    if role == "reviewer" and action in {"open", "replace"}:
        optional |= {"legacy_base", "same_model_fallback"}
    if action == "delete" and role == "reviewer" and "verdict_url" in body:
        required |= {"commit", "verdict_url"}
        require_text(body["verdict_url"], "verdict_url")
        if not body["verdict_url"].startswith("https://") or not COMMIT.fullmatch(str(body.get("commit"))):
            raise APIError(400, "Expected a published verdict URL and commit")
    if action == "verdict":
        optional.add("commit")
    if role == "advisor" and action == "replace":
        optional |= {"stage", "commit"}
    if role in {"reviewer", "advisor"} and action in {"open", "replace"}:
        optional.add("spawned_by")
    if action in LOGGED:
        optional.add("log")
    if not required <= body.keys() <= required | optional:
        raise APIError(400, "Unexpected or missing lease fields")
    if "same_model_fallback" in body and type(body["same_model_fallback"]) is not bool:
        raise APIError(400, "Expected a boolean same_model_fallback")
    if action == "publication":
        require_text(body["request"], "request")
        if role != "coder":
            raise APIError(400, "Expected a coder launch")
    if action == "verdict_receipt" and role != "reviewer":
        raise APIError(400, "Expected a reviewer for a verdict receipt")
    if action == "verdict" and (role != "reviewer" or body["verdict"] not in ("PUSH", "FIX")
                                or "commit" in body and not COMMIT.fullmatch(str(body["commit"]))
                                or not isinstance(body["findings"], str) or not body["findings"].strip()
                                or len(body["findings"]) > FINDINGS_LIMIT or "\x00" in body["findings"]):
        raise APIError(400, "Expected a reviewer PUSH or FIX verdict with a full commit SHA and findings")
    if action == "done":
        for key in body.keys() - {"action", "role"}:
            require_text(body[key], key)
        if (role != "coder" or len(body.keys() & optional) != 1 or task_branch_problem(body["branch"])
                or not PurePosixPath(body["worktree"]).is_absolute()
                or "pushed" in body and not COMMIT.fullmatch(body["pushed"])):
            raise APIError(400, "Expected a coder task branch, worktree and either a full pushed SHA or blocker")
    for key in required & (OWNER_FIELDS | {"stage"}):
        require_text(body[key], key)
    if body.get("commit") is not None:
        require_text(body["commit"], "commit")
    evidence = body.keys() & {"author_route", "legacy_base"}
    if action == "replace" and (evidence or body.keys() & {"stage", "commit"}):
        if not {"stage", "commit"} <= body.keys() or len(evidence) != (role == "reviewer"):
            raise APIError(400, "Expected the stage, reviewed commit and author evidence together")
        require_text(body["stage"], "stage")
    if action == "replace" and "previously" in body and not (evidence and type(body["previously"]) is int
                                                            and 0 <= body["previously"] < 2**63 - 1):
        raise APIError(400, "Expected a nonnegative restart count with the reviewed head")
    author = body.get("author_route")
    if "author_route" in body and not (body.get("commit") and (
            valid_route(author) or (action == "replace" and author is None))):
        raise APIError(400, "Expected an agent/model/effort author route with the reviewed commit")
    if "legacy_base" in body and not (evidence == {"legacy_base"} and body.get("commit")
                                     and isinstance(body["legacy_base"], str) and COMMIT.fullmatch(body["legacy_base"])):
        raise APIError(400, "Expected a full legacy base SHA with the reviewed commit")
    if action in {"ask", "asked"}:
        require_text(body["question"], "question")
        if not body["question"].startswith(PENDING_QUESTION) or (
                action == "asked" and body["sent"] is not None and not isinstance(body["sent"], str)):
            raise APIError(400, "Expected a pending ask: question id and the sent message id or null")
        if action == "asked" and body["sent"] is not None:
            require_text(body["sent"], "sent")
            if body["sent"].startswith(PENDING_QUESTION):
                raise APIError(400, "Expected the sent message id, not a pending ask: id")
    if "event" in body:
        try:
            validate_lease_event(body["event"])
        except ValueError as error:
            raise APIError(400, str(error)) from None
    if "log" in body:
        entry = body["log"]
        try:
            if not isinstance(entry, dict) or entry.keys() != {"kind", "text"}:
                raise ValueError("Expected an event log with a kind and a text")
            body["log"] = checked((entry["kind"], entry["text"]))
        except ValueError as error:
            raise APIError(400, str(error)) from None
    if "spawned_by" in body:
        owner = body["spawned_by"]
        if not isinstance(owner, dict) or owner.keys() != OWNER_FIELDS:
            raise APIError(400, "Expected the coder session's dispatch and terminal")
        for key, value in owner.items():
            require_text(value, key)
    if "session" in body:
        data = body["session"]
        if not isinstance(data, dict) or data.keys() != SESSION_FIELDS:
            raise APIError(400, "Expected all lease session fields")
        for key, value in data.items():
            require_text(value, key)
        body["session"] = LeaseSession(**data)
    if action == "restart" and (type(body["previously"]) is not int or not 0 <= body["previously"] < 2**63 - 1):
        raise APIError(400, "Expected a nonnegative restart count")
    if action in {"escalate", "promote"}:
        require_text(body["reason"], "reason")
        if (role != "coder" or len(body["reason"].splitlines()) != 1
                or type(body["number"]) is not int or not 0 < body["number"] < 2**63
                or action == "promote" and body["session"].tier != "hard"):
            raise APIError(400, "Expected a coder escalation with a positive number, a one-line reason and a hard successor for promotion")
    return action, role


def require_text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024 or "\x00" in value:
        raise APIError(400, f"Expected nonempty text for {field}")


def write_lease(tracking, repo, number, body):
    project = tracking.project(repo)
    action, role = lease_arguments(body)
    if action == "publication":
        if tracking.accounts is None or not tracking.accounts.reservations(
                seats.publication_matches, project.database, number, role, body["request"], body["dispatch"], body["terminal"]):
            raise APIError(409, "No matching launch reservation")
        return {"published": True}
    if action == "open":
        tracking.issue(repo, number, comments=False, caller="leases")
    recheck = same_head = None
    if action == "done":
        validate_round_head(tracking, repo, number, body)
        recheck, same_head = completion_evidence(tracking, repo, number, body)
    blocked = action == "done" and body.get("blocked") and tracking.accounts is not None
    with replacement_lock(project.database, number, role) if blocked else nullcontext():
        with tracking.lease_locks[repo]:
            with open_project(project.database) as store:
                if action == "verdict_receipt":
                    url = store.published_verdict_url(repo, number, body["dispatch"], body["terminal"])
                    if not url:
                        raise APIError(404, "No published verdict for this reviewer lease")
                    return {"url": url}
                try:
                    if blocked:
                        with store._transaction(immediate=True):
                            departing = next((row for row in store.list_leases() if row.issue == number and row.role == role), None)
                            result = apply_lease(store, repo, number, role, action, body, recheck, same_head)
                            if departing:
                                key = tracking.accounts.reservations(seats.predecessor, project.database, departing,
                                                                     "blocked:" + departing.session.dispatch, time())
                    else:
                        result = apply_lease(store, repo, number, role, action, body, recheck, same_head)
                except LeaseNotFound as error:
                    if action == "ask":
                        raise APIError(409, str(error)) from error
                    if action != "delete":
                        raise APIError(404, "Unknown lease") from error
                    result = False
                except (SessionMismatch, LeaseExists, AuthorMismatch) as error:
                    raise APIError(409, str(error)) from error
                if action == "environment":
                    return {"owned": True}
                rows = [asdict(lease) for lease in store.list_leases()]
            data = [stable_lease(row) for row in rows]
            tracking.events.publish("leases", {"repository": repo, "data": data}, immediate=True)
        if blocked and departing:
            close_blocked(tracking.accounts, project.database, departing, key)
    if action == "ask":
        return {"question": body["question"], "open": result}
    if action == "verdict":
        if result.get("accepted") and tracking.accounts is not None:
            tracking.accounts.request_check("loop")
        return result
    if tracking.accounts is not None and (action == "done" or action == "delete" and role == "coder" and result):
        tracking.accounts.request_check("loop", follow_up=True)
    if action == "done":
        return {"completed": True}
    return next((row for row in rows if row["issue"] == number and row["role"] == role), None)


def validate_round_head(tracking, repo, number, body):
    sample = tracking.issue(repo, number, comments=False, fresh=True, caller="validate_round_head")
    row = sample.get("data")
    if sample.get("stale") or not isinstance(row, dict):
        raise APIError(503, "Ticket state unavailable")
    ticket, info = read_ticket(row)
    if not ticket.open or info.branch != body["branch"]:
        raise APIError(409, "The branch does not match the open ticket")
    if sha := body.get("pushed"):
        try:
            head = GitHub().branch_head(repo, info.branch)
        except GitHubError as error:
            raise APIError(503, "Remote head unavailable") from error
        if head != sha:
            raise APIError(409, "The pushed SHA is not the remote task branch head")


def completion_evidence(tracking, repo, number, body):
    project = tracking.project(repo)
    sha = body.get("pushed")
    if not sha:
        return None, None
    with open_project(project.database) as store:
        current = store.ticket_round(repo, number)
        if not (current and current.state in ("coding", "ci_pending", "ci_green")
                and (current.head_sha, current.branch) == (sha, body["branch"])):
            return None, None
        if not any(lease.issue == number and lease.repository == repo and lease.role == "coder"
                   and (lease.session.dispatch, lease.session.terminal) == (body["dispatch"], body["terminal"])
                   for lease in store.list_leases()):
            return None, None
        if current.source == "gate":
            return None, None
        verdict = store.canonical_verdict(repo, number, sha)
        if current.source == "review" or (verdict and verdict.verdict == "FIX"):
            return None, None
    if current.source == "landing":
        return metadata_recheck(tracking, current), None
    if verdict:
        return None, None
    run = None
    if workflow := project.task_ci_workflow:
        sample = tracking.poller.commit_runs(repo, sha, Deadline(RECHECK_SECONDS))
        if sample.get("stale") or sample["error"] or sample["data"] is None:
            raise APIError(503, "Task CI runs unavailable")
        run = latest_run(sample["data"].values(), current, workflow)
        if run and run.get("status") != "completed":
            return None, (current, "ci_pending")
        if run and run.get("conclusion") == "success":
            return None, (current, "ci_green")
    if not run or run.get("conclusion") in RED:
        if recheck := metadata_recheck(tracking, current):
            if not run or json.loads(recheck).get("run") == [run["id"], run.get("run_attempt")]:
                return recheck, None
    if run:
        reference = run.get("html_url") or f"Actions run {run['id']}"
        conclusion = run.get("conclusion") or "no conclusion"
        raise APIError(409, f"Task CI ended with {conclusion} ({reference}). You must push a new head.")
    return None, None


def metadata_recheck(tracking, current):
    if not current.failure or current.source not in ("ci", "landing"):
        return None
    repo, sha, branch = current.repository, current.head_sha, current.branch
    failure = json.loads(current.failure)
    if failure["head"] != sha or not failure["pulls"]:
        return None
    failed_at = metadata_failed_at(failure["checks"] if "checks" in failure
                                   else failed_jobs(tracking, repo, *failure["run"]))
    if failed_at is None:
        return None
    pulls = LandingPulls(repo, branch, failure["base"])
    try:
        edited = [pull for pull in pulls.listed()
                  if pull["number"] in failure["pulls"]
                  and (pull["headRefOid"], pull["baseRefName"]) == (sha, failure["base"])
                  and timestamp(pull.get("lastEditedAt")) > failed_at]
        if len(edited) != 1 or any(
                row["bucket"] in ("fail", "cancel") and (row["name"], row["bucket"]) != (METADATA_CHECK, "fail")
                for row in pulls.required_checks(edited[0])[1]):
            return None
    except GitHubError as error:
        raise APIError(503, "Pull request unavailable") from error
    return json.dumps(failure | {"admitted": True, "at": failed_at})


def failed_jobs(tracking, repo, run_id, attempt):
    sample = readable(tracking.poller.attempt_jobs(repo, run_id, attempt, Deadline(RECHECK_SECONDS)))
    if sample["attempt"] != attempt:
        return []
    return [(job.get("name"), job.get("conclusion") in RED, job.get("completed_at"))
            for job in sample["jobs"] if job.get("conclusion") not in PASSED]


def readable(sample):
    if sample["error"] or sample["data"] is None:
        raise APIError(503, "CI jobs unavailable")
    return sample["data"]


def apply_lease(store, repo, number, role, action, body, recheck=None, same_head=None):
    author = body.get("author_route", body.get("legacy_base"))
    fallback = body.get("same_model_fallback", False)
    if action == "open":
        try:
            with store._transaction(immediate=True):
                if author:
                    write_head_author(store, number, body["commit"], author)
                store.open_lease(number, role, repository=repo, stage=body["stage"], session=body["session"],
                                 commit=body.get("commit"), spawned_by=body.get("spawned_by"), log=body.get("log"),
                                 same_model_fallback=fallback)
        except LeaseExists:
            if not any(lease.issue == number and lease.role == role and lease.session == body["session"]
                       for lease in store.list_leases()):
                raise
        return
    owner = {key: body[key] for key in OWNER_FIELDS}
    if action == "environment":
        return store.require_environment(number, role, **owner)
    if action == "done":
        try:
            return store.complete_round(repo, number, branch=body["branch"], worktree=body["worktree"],
                                        pushed=body.get("pushed"), blocked=body.get("blocked"),
                                        recheck=recheck, same_head=same_head,
                                        **owner)
        except RoundConflict as error:
            raise APIError(409, str(error)) from error
    if action == "verdict":
        return store.record_verdict(repo, number, body["verdict"], body.get("commit"), body["findings"],
                                    log=body["log"], **owner)
    if action == "asked":
        if not store.finish_owned_question(body["question"], number, role, owner["dispatch"], owner["terminal"],
                                           body["sent"]):
            raise APIError(409, "No pending question from this session")
        return None
    if action == "ask":
        admitted = store.open_owned_question(body["question"], number, role, **owner)
        if admitted is False:
            raise SessionMismatch(f"This session cannot register a question on the lease for issue {number} ({role}).")
        return admitted
    if action == "update":
        return store.update_lease(number, role, **owner, event=body.get("event"))
    with store.owned_lease(number, role, **owner) as commit:
        if action == "prompted":
            store.mark_prompted(number, role)
        elif action == "stage":
            if author:
                write_head_author(store, number, body["commit"], author)
            store.set_stage(number, role, body["stage"], body.get("commit", commit))
        elif action == "replace":
            if body.keys() & {"author_route", "legacy_base"}:
                stage_reviewed_head(store, number, body["stage"], body["commit"], author, body.get("previously"))
            elif "stage" in body:
                store.set_stage(number, role, body["stage"], body["commit"])
            store.replace_session(number, role, body["session"], spawned_by=body.get("spawned_by"), log=body.get("log"),
                                  same_model_fallback=fallback)
        elif action == "restart":
            store.raise_restarts(number, role, previously=body["previously"])
        elif action == "escalate":
            store.record_escalation(number, body["number"], body["reason"])
        elif action == "promote":
            store.promote_coder(number, body["session"], body["number"], body["reason"], log=body.get("log"))
        else:
            if "verdict_url" in body:
                if body["commit"] != commit:
                    raise SessionMismatch("Reviewer commit changed before publication")
                store.save_legacy_receipt(repo, number, owner["dispatch"], owner["terminal"], commit, body["verdict_url"])
            return store.delete_lease(number, role, log=body.get("log"))
