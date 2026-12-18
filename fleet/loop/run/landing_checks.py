from pathlib import Path

from fleet.loop.run import landing_tracking, metadata, rounds
from fleet.loop.run.briefs import progress_path
from fleet.loop.run.inputs import TrackingError

METADATA_TIMEOUT = 600


class LandingWait(TrackingError):
    pass


def missing_metadata(loop, state, checks):
    if loop.clock() - state.updated_at >= METADATA_TIMEOUT and not any(row["name"] == rounds.METADATA_CHECK for row in checks):
        raise LandingWait("no required PR metadata check appeared on the landing head within 10 minutes")


def metadata_pending(loop, store, state, pulls, pull, runs, checks, sample, metadata_only):
    name = rounds.METADATA_CHECK
    rows = [row for row in checks if row["name"] == name]
    if not rows:
        if not (metadata_only or metadata.correction(state) or pulls.requires_check(name, pull)):
            return False
        pulls.draft(pull)
        missing_metadata(loop, state, checks)
        return True
    if metadata.pending(state.head_sha, runs, rows) or any(row["bucket"] in ("pending", "cancel") for row in rows):
        pulls.draft(pull)
        return True
    failed = next((row for row in rows if row["bucket"] == "fail"), None)
    if not failed:
        return False
    pulls.draft(pull)
    if any(row["bucket"] == "pending" for row in checks):
        return True
    errors = metadata.failure_details(loop.tracking, state, failed, runs)
    fresh = loop.tracking.commit_runs(state.repository, state.head_sha).values()
    pending, checks = pulls.required_checks(pull)
    current = pulls.find()
    if (pending or failed not in checks or metadata.pending(state.head_sha, fresh, rows)
            or any(row["bucket"] == "cancel" or row["bucket"] == "fail" and row["name"] != name for row in checks)
            or rounds.latest_run(fresh, state, loop.tracking.task_workflow(state.repository)) != sample
            or not current or current["autoMergeRequest"]
            or (current["number"], current["headRefOid"]) != (pull["number"], state.head_sha)):
        return True
    failure = rounds.failure_record(state, pulls.base, [pull["number"]], green_ci=not metadata_only,
                                    metadata=True, failed_title=pull["title"], failed_body=pull["body"])
    notes = (f"{name} failed on {state.head_sha}. Fix the PR body in "
             f"roadmap/tickets/{state.issue}/pr-body.md before preparing the empty commit.\n{errors}")
    store.settle_landing(state, "landing_retry", notes=notes, failure=failure)
    return True


def retry_required_checks(loop, project, store, state, number, failed):
    notes = "\n".join((f"Required checks failed on {state.head_sha}.",
                       *(f"{row['name']} {row.get('link') or ''}".rstrip() for row in failed)))
    evidence = [[row["name"], row["bucket"] == "fail", row.get("completedAt")] for row in failed]
    retry_landing(loop, project, store, state, number, notes, {"rows": failed}, checks=evidence)


def retry_landing(loop, project, store, state, number, notes, compared, **evidence):
    blocked, parked = landing_tracking.park(loop.tracking, state, project, **compared)
    failure = rounds.failure_record(state, project.base_branch, [number], **evidence, **parked)
    store.settle_landing(state, "landing_retry", notes=notes, failure=failure, blocked=blocked)


def landing_metadata(loop, project, state, pull, plan=None):
    if pull and rounds.admitted_failure(state):
        return metadata.with_closing(state.issue, pull["title"], pull["body"].strip(), plan)
    path = progress_path(project.root, state.issue).with_name("pr-body.md")
    parsed = metadata.parse_body(state.issue, pull_body(loop, project, state, path), plan)
    if not parsed:
        raise LandingWait("the landing pr-body.md has no Title: first line")
    return parsed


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
