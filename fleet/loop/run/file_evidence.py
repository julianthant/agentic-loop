import json

from fleet.github.checkout import PINNED, git
from fleet.github.client import GitHub
from fleet.loop.decide import base_red
from fleet.loop.run.inputs import failed_run_jobs
from fleet.loop.run.settlement import posted
from fleet.loop.issue import decision_issue
from fleet.store import open_project
from fleet.store.authors import COMMIT
from fleet.store.runs import list_runs


def available(root, sha):
    if not COMMIT.fullmatch(sha or ""):
        return False
    if not git(root, "cat-file", "-e", f"{sha}^{{commit}}")[0]:
        return True
    return not git(root, *PINNED, "fetch", "--no-write-fetch-head", "--no-tags", "--refmap=", "origin", sha)[0]


def ancestor(root, older, newer):
    return older == newer or not git(root, "merge-base", "--is-ancestor", older, newer)[0]


def merge_base(root, head, tip):
    if available(root, head) and available(root, tip):
        code, base = git(root, "merge-base", "--all", head, tip)
        if not code and COMMIT.fullmatch(base):
            return base


def untouched(root, base, head, files):
    return not git(root, "--literal-pathspecs", "diff", "--quiet", "--no-ext-diff", "--no-renames",
                   base, head, "--", *sorted(files))[0]


def verdict(project, base):
    for row in list_runs(project.database):
        if row["outcome"] in ("pass", "fail") and ancestor(project.root, row["sha"], base):
            return row


def failure_files(tracking, repo, samples, keys):
    files = set()
    for path, (run, jobs) in samples.items():
        names = {name for workflow, name in keys if workflow == path}
        if not names:
            continue
        if run.get("conclusion") != "failure":
            return set()
        errors = list(failed_run_jobs(tracking, repo, run["head_sha"], run["id"]))
        for name in names:
            matches = [job for job in errors if job["name"] == name]
            [job] = [job for job in jobs if job["name"] == name]
            if (job["conclusion"] != "failure" or len(matches) != 1
                    or matches[0].get("job_id") != job.get("id")
                    or not (paths := base_red.failed_files(matches[0]))):
                return set()
            files.update(paths)
    return files


def park(tracking, project, state, tip, samples, keys):
    files = failure_files(tracking, state.repository, samples, keys)
    if not files:
        return None, {}
    base = merge_base(project.root, state.head_sha, tip)
    if not base or not untouched(project.root, base, state.head_sha, files):
        return None, {}
    row = verdict(project, base)
    if row and row["outcome"] == "fail" and files <= {item["path"] for item in row["red"]}:
        return base_red.file_park(base, keys, files, f"full-suite failure on {row['sha']}", suite=row["id"])
    return None, {}


def announce(tracking, project, state, saved):
    body = (f"{state.blocked}\n\nTask {state.head_sha} failed in "
            + ", ".join(f"`{path}`" for path in saved["files"]) + f". Evidence: {saved['evidence']}.")
    with open_project(project.database) as store:
        if not store.match_unleased_round(state):
            return
        comments = decision_issue(tracking, *state.key).get("comments") or []
        url = posted(comments, body) or GitHub().comment(*state.key, body)
        failure = json.loads(state.failure)
        failure["base_red"]["comment"] = url
        store.record_round_failure(state, json.dumps(failure))


def recovered(loop, project, state, saved, head):
    if not saved.get("comment"):
        announce(loop.tracking, project, state, saved)
        return False
    if not head or not available(project.root, head) or not ancestor(project.root, saved["base"], head):
        return False
    row = verdict(project, head)
    if not row or row["id"] == saved.get("suite") or not ancestor(project.root, saved["base"], row["sha"]):
        return False
    return row["outcome"] == "pass" or set(saved["files"]) <= set((row["comparison"] or {}).get("newly_green", []))
