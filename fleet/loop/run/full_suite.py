import json
from uuid import uuid4

from fleet.config.machine import WSL_HOST
from fleet.config.project import ConfigError, load_project
from fleet.loop.run.inputs import TrackingError
from fleet.orca import Orca, OrcaError

GRACE = 600
CALL_TIMEOUT = 120
FILE_LIMIT, ERROR_LIMIT = 1000, 400

HOST_SCRIPT = r"""
import fcntl, json, os, signal, subprocess, sys, time, uuid
from pathlib import Path

LOG_LIMIT, CHUNK = 5_000_000, 100_000


def read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def write(path, value):
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps(value), encoding="utf-8")
    draft.replace(path)


def supervise(checkout, home, command, sha, limit):
    start = time.monotonic()
    code, reason = None, None
    environment = os.environ | {"FLEET_RESULT_FILE": str(home / "result.json")}
    steps = (["git", "fetch", "--quiet", "origin"], ["git", "checkout", "--quiet", "--detach", sha],
             [*command, "--sha", sha])
    with open(home / "log", "wb") as log:
        for number, argv in enumerate(steps):
            child = None
            try:
                child = subprocess.Popen(argv, cwd=checkout, env=environment, stdin=subprocess.DEVNULL, stdout=log,
                                         stderr=log, start_new_session=True)
                code = child.wait(max(0, limit - (time.monotonic() - start)))
            except subprocess.TimeoutExpired:
                reason = f"exceeded the time limit of {limit // 60} minutes"
            except OSError as error:
                reason = f"could not start {argv[0]}: {error.strerror}"
            if child:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except OSError:
                    pass
            if not reason and code and number < len(steps) - 1:
                reason = f"git {argv[1]} failed in the runner checkout"
            if reason:
                break
    write(home / "done.json", {"code": code, "reason": reason, "duration": time.monotonic() - start})


def step(checkout, home, request):
    with open(home / "alive", "a") as alive:
        job = json.loads(read(home / "job.json") or "null")
        try:
            fcntl.flock(alive, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "running", "sha": job["sha"]}
        if job and job["id"] not in request["recorded"]:
            done = json.loads(read(home / "done.json") or "null")
            return {"state": "done", **job, "done": done, "result": read(home / "result.json")}
        for name in ("done.json", "result.json", "log"):
            (home / name).unlink(missing_ok=True)
        write(home / "job.json", {"id": uuid.uuid4().hex, "sha": request["sha"], "started_at": time.time()})
        subprocess.Popen([sys.executable, "-c", "import sys; exec(sys.argv[1])", sys.argv[1], "supervise", str(checkout),
                          json.dumps(request)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(alive.fileno(),))
        return {"state": "running", "sha": request["sha"]}


def main():
    action, checkout, request = sys.argv[2], Path.home() / sys.argv[3], json.loads(sys.argv[4])
    found = None
    if checkout.is_dir():
        found = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--absolute-git-dir"], capture_output=True,
                               text=True, timeout=30)
    if found is None or found.returncode:
        print(json.dumps({"state": "missing"}))
        return
    home = Path(found.stdout.strip()) / "fleet-runner"
    home.mkdir(exist_ok=True)
    if action == "supervise":
        supervise(checkout, home, request["command"], request["sha"], request["limit"])
    elif action == "log":
        text = read(home / "log") or ""
        if len(text) > LOG_LIMIT:
            text = f"[log cut to its last {LOG_LIMIT} characters; the host keeps all of it]\n" + text[-LOG_LIMIT:]
        end = request["offset"] + CHUNK
        print(json.dumps({"text": text[request["offset"]:end], "next": end if end < len(text) else None}))
    else:
        with open(home / "gate", "a") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            print(json.dumps(step(checkout, home, request)))


main()
"""


def outcome_of(done, result):
    if done is None:
        return "not run", "the runner process stopped without a result", []
    if done["reason"]:
        return "not run", done["reason"], []
    code = done["code"]
    if code not in (0, 1):
        return "not run", f"the command could not run (exit {code})", []
    try:
        files = json.loads(result)["files"]
        red = [{"path": str(row["path"]), "error": str(row["error"] or "")[:ERROR_LIMIT]}
               for row in files if {"pass": False, "fail": True}[row["status"]]]
    except (KeyError, TypeError, ValueError):
        return "not run", f"the command exited {code} without a valid result file", []
    if bool(red) != bool(code):
        return "not run", f"the command exited {code} but its result lists {len(red)} red files", []
    if len(red) > FILE_LIMIT:
        return "fail", f"{len(red) - FILE_LIMIT} more red files are only in the log", red[:FILE_LIMIT]
    return ("fail" if red else "pass"), None, red


class FullSuite:
    def __init__(self, loop, connect=lambda environment: Orca(environment=environment)):
        self.loop, self.connect = loop, connect
        self._running = {}

    def check(self, project):
        if self.loop.paused or not (project.root / "fleet.toml").is_file():
            return []
        report = {"repository": project.repository, "issue": 0, "role": "loop", "kind": "full suite"}
        try:
            config = load_project(project.root)
        except (ConfigError, OSError, UnicodeError) as error:
            return [report | {"state": f"failed: {error}"}]
        if "full_suite" in config:
            self.loop.jobs.submit((project.repository, "full suite"), lambda: self._work(project, config),
                                  report=report)
        return []

    def _work(self, project, config):
        repo, suite = project.repository, config["full_suite"]
        head = self.loop.tracking.heads(repo).get(config["staging_branch"])
        runs = self.loop.tracking._send("GET", "runner", {"repo": repo})["runs"]
        running = self._running.get(repo)
        if head is None or not running and runs and runs[0]["sha"] == head:
            return None
        limit = suite.get("timeout_minutes", 60) * 60
        environment = self.loop.machine["hosts"].get(WSL_HOST, {}).get("environment")
        if not environment:
            return self._record(project, head, "the machine config has no hosts.wsl.environment")
        checkout = config["hosts"][WSL_HOST]["checkout"]
        try:
            orca = self.connect(environment)
            reply = self._call(orca, "step", checkout, {"sha": head, "command": suite["command"], "limit": limit,
                                                        "recorded": [run["id"] for run in runs]})
            if reply["state"] == "running":
                if not running or running[0] != reply["sha"]:
                    self._running[repo] = reply["sha"], self.loop.clock() + limit + GRACE
                return f"running {reply['sha'][:7]}"
            if reply["state"] == "missing":
                return self._record(project, head, "the runner checkout is missing")
            log = self._log(orca, checkout)
        except (OrcaError, OSError, ValueError) as error:
            if running and self.loop.clock() < running[1]:
                return f"waiting: runner host unreachable: {error}"
            return self._record(project, running[0] if running else head, f"the runner host is unreachable: {error}")
        folder = project.database.parent / "runner"
        folder.mkdir(exist_ok=True)
        (folder / f"{reply['id']}.log").write_text(log, encoding="utf-8")
        outcome, reason, red = outcome_of(reply["done"], reply["result"])
        done = reply["done"] or {}
        return self._post(project, {"id": reply["id"], "sha": reply["sha"], "started_at": reply["started_at"],
                                    "duration": done.get("duration", 0), "outcome": outcome, "reason": reason,
                                    "red": red, "log": f"runner/{reply['id']}.log"})

    def _record(self, project, sha, reason):
        return self._post(project, {"id": uuid4().hex, "sha": sha, "started_at": self.loop.clock(), "duration": 0,
                                    "outcome": "not run", "reason": reason, "red": [], "log": None})

    def _post(self, project, run):
        reply = self.loop.tracking._send("POST", "runner", {"repo": project.repository}, run)
        if reply.get("recorded") != run["id"]:
            raise TrackingError("tracking did not record the full-suite run")
        self._running.pop(project.repository, None)
        return f"{run['outcome']} {run['sha'][:7]}" + (f": {run['reason']}" if run["reason"] else "")

    def _log(self, orca, checkout):
        parts, offset = [], 0
        while offset is not None:
            reply = self._call(orca, "log", checkout, {"offset": offset})
            parts.append(reply["text"])
            offset = reply["next"]
        return "".join(parts)

    def _call(self, orca, action, checkout, request):
        code, output = orca.terminal_output(["python3", "-c", "import sys; exec(sys.argv[1])", HOST_SCRIPT, action,
                                             checkout, json.dumps(request)], CALL_TIMEOUT)
        if code:
            raise OrcaError(f"the runner {action} call exited {code}")
        return json.loads(output)
