import json
from base64 import b64decode, b64encode
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from fleet.config.machine import WSL_HOST, paired_wsl
from fleet.config.project import ConfigError, load_project
from fleet.loop.run.inputs import TrackingError
from fleet.orca import Orca, OrcaError

GRACE = 600
CALL_TIMEOUT = 120
RED_PAGE = 384 * 1024

HOST_SCRIPT = r"""
import base64, fcntl, json, os, signal, subprocess, sys, time
from pathlib import Path

PAGE_BYTES = 96 * 1024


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
    status = ["git", "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"]
    steps = (["git", "fetch", "--quiet", "origin"],
             ["git", "checkout", "--quiet", "--detach", "--no-overwrite-ignore", sha],
             status, [*command, "--sha", sha])
    with open(home / "log", "wb") as log:
        for number, argv in enumerate(steps):
            child = None
            try:
                child = subprocess.Popen(argv, cwd=checkout, env=environment, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE if argv is status else log, stderr=log,
                                         start_new_session=True)
                output, _ = child.communicate(timeout=max(0, limit - (time.monotonic() - start)))
                code = child.returncode
                if output and not code:
                    log.write(output)
                    reason = "the runner checkout is dirty"
            except subprocess.TimeoutExpired:
                reason = f"exceeded the time limit of {limit // 60} minutes"
            except OSError as error:
                reason = f"could not start {argv[0]}: {error.strerror}"
            if child:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
                if child.stdout is not None:
                    child.stdout.close()
            if not reason and code and number < len(steps) - 1:
                reason = f"git {argv[1]} failed in the runner checkout"
            if reason:
                break
    write(home / "done.json", {"code": code, "reason": reason, "duration": time.monotonic() - start})


def step(checkout, home, request, launch):
    with open(home / "alive", "a") as alive:
        job = json.loads(read(home / "job.json") or "null")
        try:
            fcntl.flock(alive, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "running" if job["id"] == request.get("id") else "busy", "sha": job["sha"]}
        if not request:
            return {"state": "ready"}
        if job and job["id"] == request["id"]:
            return {"state": "done", "done": json.loads(read(home / "done.json") or "null")}
        if not launch or time.time() >= request["deadline"]:
            return {"state": "expired"}
        for name in ("done.json", "result.json", "log"):
            (home / name).unlink(missing_ok=True)
        write(home / "job.json", {"id": request["id"], "sha": request["sha"]})
        subprocess.Popen([sys.executable, "-c", "import sys; exec(sys.argv[1])", sys.argv[1], "supervise", str(checkout),
                          json.dumps(request)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(alive.fileno(),))
        return {"state": "running", "sha": request["sha"]}


def page(home, request):
    job = json.loads(read(home / "job.json") or "null")
    if not job or job["id"] != request["id"]:
        return {"state": "changed"}
    path = home / {"result": "result.json", "log": "log"}[request["kind"]]
    if not path.is_file():
        return {"data": "", "next": None}
    with path.open("rb") as file:
        offset = request["offset"]
        file.seek(offset)
        data = file.read(PAGE_BYTES)
        end = offset + len(data)
        more = bool(file.read(1))
    return {"data": base64.b64encode(data).decode(), "next": end if more else None}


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
    else:
        with open(home / "gate", "a") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            if action == "page":
                reply = page(home, request)
            else:
                reply = step(checkout, home, request, launch=action == "step")
            print(json.dumps(reply))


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
        if not isinstance(files, list):
            raise ValueError("files must be a list")
        red = []
        for row in files:
            path, status, error = row["path"], row["status"], row["error"]
            if (not isinstance(path, str) or not path.strip() or status not in ("pass", "fail")
                    or error is not None and not isinstance(error, str)):
                raise ValueError("invalid file row")
            if status == "fail":
                red.append({"path": path, "error": error or ""})
    except (KeyError, TypeError, ValueError):
        return "not run", f"the command exited {code} without a valid result file", []
    if bool(red) != bool(code):
        return "not run", f"the command exited {code} but its result lists {len(red)} red files", []
    return ("fail" if red else "pass"), None, red


class FullSuite:
    def __init__(self, loop, connect=lambda environment: Orca(environment=environment)):
        self.loop, self.connect = loop, connect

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
        head = self.loop.tracking.heads(repo).get(config["base_branch"])
        where = {"repo": repo}
        send = self.loop.tracking._send
        state = send("GET", "runner", where | {"state": "1"})
        run = state["pending"]
        if run is None and (head is None or state["last_sha"] == head):
            return None
        limit = suite.get("timeout_minutes", 60) * 60
        environment = self.loop.machine["hosts"].get(WSL_HOST, {}).get("environment")
        checkout = config["hosts"][WSL_HOST]["checkout"]
        reason = None
        orca = None
        if not paired_wsl(environment):
            reason = "hosts.wsl.environment must name a paired Orca environment"
        elif run is None:
            try:
                orca = self.connect(environment)
                probe = self._call(orca, "probe", checkout, {})
            except (OrcaError, OSError, ValueError) as error:
                reason = f"the runner host is unreachable: {error}"
            else:
                if probe["state"] == "busy":
                    return f"waiting: runner is still occupied by {probe['sha'][:7]}"
                if probe["state"] == "missing":
                    reason = "the runner checkout is missing"
        if run is None:
            now = self.loop.clock()
            proposed = {"id": uuid4().hex, "sha": head, "started_at": now, "deadline": now + limit + GRACE}
            run = send("POST", "runner", where, {"reserve": proposed})["pending"]
            if run is None or run["id"] != proposed["id"]:
                return None
        if reason:
            return self._record(project, run, reason)
        try:
            if orca is None:
                orca = self.connect(environment)
            if self.loop.clock() >= run["deadline"]:
                reply = self._call(orca, "lookup", checkout, {"id": run["id"]})
            else:
                reply = self._call(orca, "step", checkout, run | {"command": suite["command"], "limit": limit})
            if reply["state"] == "busy":
                if self.loop.clock() >= run["deadline"]:
                    return self._record(project, run, "the runner checkout was still occupied at the deadline")
                return f"waiting: runner is still occupied by {reply['sha'][:7]}"
            if reply["state"] == "running":
                if self.loop.clock() >= run["deadline"]:
                    return self._record(project, run, "the runner did not stop after its time limit")
                return f"running {run['sha'][:7]}"
            if reply["state"] == "missing":
                return self._record(project, run, "the runner checkout is missing")
            if reply["state"] == "expired":
                return self._record(project, run, "the reservation expired before the runner started")
            result = b"".join(self._pages(orca, checkout, run["id"], "result"))
            log = self._save_log(project, orca, checkout, run["id"])
        except (OrcaError, OSError, ValueError) as error:
            if self.loop.clock() < run["deadline"]:
                return f"waiting: runner host unreachable: {error}"
            return self._record(project, run, f"the runner host is unreachable: {error}")
        outcome, reason, red = outcome_of(reply["done"], result)
        done = reply["done"] or {}
        return self._post(project, run, outcome, reason, red, done.get("duration"), log)

    def _record(self, project, run, reason):
        return self._post(project, run, "not run", reason, [], None, None)

    def _post(self, project, run, outcome, reason, red, duration, log):
        ident = run["id"]
        if duration is None:
            now = self.loop.clock()
            duration = now - run["started_at"] if now >= run["deadline"] else 0
        record = {key: run[key] for key in ("id", "sha", "started_at")}
        record.update(duration=duration, outcome=outcome, reason=reason, log=log)
        send = self.loop.tracking._send
        where = {"repo": project.repository}
        if red:
            encoded = json.dumps(red).encode()
            for number, offset in enumerate(range(0, len(encoded), RED_PAGE), 1):
                data = b64encode(encoded[offset:offset + RED_PAGE]).decode()
                send("POST", "runner", where, {"id": ident, "page": number, "data": data})
            record["pages"] = number
        else:
            record["red"] = []
        reply = send("POST", "runner", where, record)
        if reply.get("recorded") != ident:
            raise TrackingError("tracking did not record the full-suite run")
        return f"{outcome} {run['sha'][:7]}" + (f": {reason}" if reason else "")

    def _save_log(self, project, orca, checkout, ident):
        location = f"runner/{ident}.log"
        final = project.database.parent / location
        final.parent.mkdir(exist_ok=True)
        with NamedTemporaryFile(dir=final.parent, delete=False) as draft:
            temporary = Path(draft.name)
            try:
                for data in self._pages(orca, checkout, ident, "log"):
                    draft.write(data)
                draft.close()
                temporary.replace(final)
            finally:
                temporary.unlink(missing_ok=True)
        return location

    def _pages(self, orca, checkout, ident, kind):
        offset = 0
        while offset is not None:
            reply = self._call(orca, "page", checkout, {"id": ident, "kind": kind, "offset": offset})
            if "data" not in reply:
                raise OrcaError(f"the runner changed jobs while reading the {kind}")
            data = b64decode(reply["data"], validate=True)
            following = reply["next"]
            if following is not None and (not data or following != offset + len(data)):
                raise OrcaError(f"the runner returned an invalid {kind} page")
            yield data
            offset = following

    def _call(self, orca, action, checkout, request):
        code, output = orca.terminal_output(["python3", "-c", "import sys; exec(sys.argv[1])", HOST_SCRIPT, action,
                                             checkout, json.dumps(request)], CALL_TIMEOUT)
        if code:
            raise OrcaError(f"the runner {action} call exited {code}")
        return json.loads(output)
