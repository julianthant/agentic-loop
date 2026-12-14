import re

from fleet.loop.escalation import RED, timestamp

FAILURE_PATH = re.compile(
    r"^(?:(?:FAIL(?:ED)?|ERROR)\s+(?:\[[^]]+\]\s+)?|(?=\S+:\d+:))(?:\./)?"
    r"([\w./-]+\.\w+)(?=[:\s]|$)"
)
TEST_PATH = re.compile(r"(?:^|/)(?:__tests__|tests?|specs?)/|(?:^|/)test_|[._-](?:test|spec)\.")
NON_TEST = re.compile(r"\b(?:lint|static|type[ -]?check|pr metadata)\b", re.I)
BASE_WAIT = "Waiting on: base"


def waiting(state):
    return state.state in ("ci_failed", "landing_retry") and (state.blocked or "").startswith(BASE_WAIT)


def latest_runs(runs, branch, sha, *, base):
    latest = {}
    for run in runs:
        if run.get("head_sha") != sha or run.get("head_branch") != branch:
            continue
        if base and run.get("event") == "pull_request":
            continue
        path = run.get("path")
        order = (run.get("run_number") or 0, run.get("run_attempt") or 0, timestamp(run.get("created_at")), run["id"])
        if path not in latest or order > latest[path][0]:
            latest[path] = (order, run)
    return {path: run for path, (_, run) in latest.items()}


def results(samples):
    found = {}
    for path, (run, jobs) in samples.items():
        for job in jobs:
            key = path, job.get("name")
            done = run.get("status") == job.get("status") == "completed"
            found[key] = job.get("conclusion") if done and key not in found and all(key) else None
    return found


def failures(samples, failed_run):
    if failed_run:
        current = samples.get(failed_run.get("path"))
        if not current or current[0] != failed_run:
            return set()
    keys = set()
    for path, (run, jobs) in samples.items():
        failed = {(path, job.get("name")) for job in jobs if job.get("conclusion") in RED}
        if run.get("conclusion") in RED and not failed:
            return set()
        keys.update(failed)
    branch = results(samples)
    return keys if all(branch[key] in RED for key in keys) else set()


def also_red(found, keys):
    return bool(keys) and all(found.get(key) in RED for key in keys)


def required_proven(samples, keys, rows):
    seen = set()
    for row in rows:
        matches = [(path, job.get("name")) for path, (run, jobs) in samples.items()
                   if not row.get("workflow") or row["workflow"] == run.get("name")
                   for job in jobs if job.get("name") == row["name"]]
        if row["bucket"] != "fail" or len(matches) != 1 or matches[0] not in keys or matches[0] in seen:
            return False
        seen.add(matches[0])
    return True


def park(base, keys):
    names = ", ".join(sorted({name for _, name in keys}))
    reason = f"{BASE_WAIT} {base} also fails {names}. The round resumes when the base runs them green."
    checks = [{"path": path, "name": name} for path, name in sorted(keys)]
    return reason, {"base_red": {"base": base, "checks": checks}}


def green(found, saved):
    return bool(saved) and all(found.get((check["path"], check["name"])) == "success" for check in saved)


def failed_files(job):
    lines = job["errors"]
    if NON_TEST.search(job["name"]) or job.get("error") or len(lines) >= 20 or any(len(line) >= 300 for line in lines):
        return set()
    files = set()
    for line in lines:
        text = line.removeprefix("##[error]").strip()
        match = FAILURE_PATH.match(text)
        if match:
            path = match[1]
            if path.startswith("/") or ".." in path.split("/") or not TEST_PATH.search(path):
                return set()
            files.add(path)
        elif re.match(r"^(?:FAIL(?:ED)?|ERROR)\b", text):
            return set()
    return files


def file_park(base, keys, files, evidence, **details):
    reason, data = park(base, keys)
    data["base_red"].update(files=sorted(files), evidence=evidence, **details)
    return reason, data


def candidate(latest, paths, after):
    if after:
        return all(path in latest and latest[path].get("status") == "completed"
                   and latest[path].get("conclusion") == "success" and latest[path]["id"] > after[path]
                   for path in paths)
    return any(path in latest and latest[path].get("status") == "completed"
               and latest[path].get("conclusion") == "failure" for path in paths)
