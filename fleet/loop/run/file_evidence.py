import json

from fleet.github.checkout import PINNED, git
from fleet.github.client import GitHub
from fleet.loop.decide import base_red
from fleet.loop.issue import decision_issue
from fleet.loop.run.inputs import failed_run_jobs
from fleet.loop.run.settlement import posted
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


def failure_files(tracking, repo, samples, keys, reports):
    files = set()
    for path, (run, jobs) in samples.items():
        names = {name for workflow, name in keys if workflow == path}
        if not names:
            continue
        if run.get("conclusion") != "failure":
            return set()
        errors = reports.get(run["id"])
        if errors is None:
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


def park(tracking, project, state, tip, samples, keys, reports):
    files = failure_files(tracking, state.repository, samples, keys, reports)
    if not files:
        return None, {}
    base = merge_base(project.root, state.head_sha, tip)
    if not base or not untouched(project.root, base, state.head_sha, files):
        return None, {}
    runs = {path: samples[path][0]["id"] for path, _ in keys}
    row = verdict(project, base)
    if row and row["outcome"] == "fail" and files <= {item["path"] for item in row["red"]}:
        return base_red.file_park(base, keys, files, f"full-suite failure on {row['sha']}", suite=row["id"], runs=runs)
    # An older pass cannot rule out a regression introduced since that suite ran.
    if row and row["sha"] == base:
        return None, {}
    if proof := peer_evidence(tracking, project, state, tip, base, files, runs):
        return base_red.file_park(base, keys, files, proof, runs=runs)
    return None, {}


def announce(tracking, project, state, saved):
    body = (f"{base_red.BASE_WAIT} {saved['base']}\n\nTask {state.head_sha} failed in "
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
    if row and row["id"] != saved.get("suite") and ancestor(project.root, saved["base"], row["sha"]):
        if row["outcome"] == "pass" or set(saved["files"]) <= set((row["comparison"] or {}).get("newly_green", [])):
            return True
    return head != saved["base"] and green_task(loop.tracking, project, state, saved, head)


def candidates(tracking, state, tip, base, root, paths, *, after=None):
    repo = state.repository
    heads = tracking.heads(repo)
    runs = tracking.runs(repo).values()
    branches = {run["head_branch"] for run in runs if run.get("path") in paths
                and (run.get("head_branch") or "").startswith("task/")
                and heads.get(run["head_branch"]) == run.get("head_sha")}
    for branch in sorted(branches):
        head = heads[branch]
        if head == state.head_sha or (not after and branch == state.branch):
            continue
        latest = base_red.latest_runs(runs, branch, head, base=False)
        if not base_red.candidate(latest, paths, after):
            continue
        common = merge_base(root, head, tip)
        if not common or (after and common == base) or not ancestor(root, base, common):
            continue
        fresh = base_red.latest_runs(tracking.commit_runs(repo, head).values(), branch, head, base=False)
        if base_red.candidate(fresh, paths, after):
            yield branch, head, common, fresh


def peer_evidence(tracking, project, state, tip, base, files, paths):
    proof = {path: {} for path in files}
    for branch, head, common, latest in candidates(tracking, state, tip, base, project.root, paths):
        red = set()
        for path in paths:
            run = latest.get(path)
            if run and run.get("status") == "completed" and run.get("conclusion") == "failure":
                for job in failed_run_jobs(tracking, state.repository, head, run["id"]):
                    if job.get("conclusion", "failure") == "failure":
                        red.update(base_red.failed_files(job))
        for path in files & red:
            if untouched(project.root, common, head, [path]):
                proof[path][head] = branch
        if all(len(peers) >= 2 for peers in proof.values()):
            return "; ".join(f"`{path}` on " + ", ".join(f"`{name}` ({sha})" for sha, name in peers.items())
                             for path, peers in sorted(proof.items()))


def green_task(tracking, project, state, saved, head):
    paths = set(saved["runs"])
    for _, sha, common, latest in candidates(tracking, state, head, saved["base"], project.root,
                                              paths, after=saved["runs"]):
        if not untouched(project.root, common, sha, saved["files"]):
            continue
        samples = {path: (latest[path], tracking.jobs(state.repository, latest[path]["id"])) for path in paths}
        if base_red.green(base_red.results(samples), saved["checks"]):
            return True
    return False
