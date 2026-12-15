DIRTY_CHECKOUT = "the runner checkout is dirty"
TIME_LIMIT = "exceeded the time limit of {} minutes"
GIT_FAILED = "git {} failed in the runner checkout"
GIT_STEPS = ("fetch", "checkout", "status")

HOST_SCRIPT = f"""
DIRTY_CHECKOUT = {DIRTY_CHECKOUT!r}
TIME_LIMIT = {TIME_LIMIT!r}
GIT_FAILED = {GIT_FAILED!r}
""" + r"""
import base64, fcntl, json, os, signal, stat, subprocess, sys, time
from pathlib import Path

PAGE_BYTES = 48 * 1024


def read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def write(path, value):
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps(value), encoding="utf-8")
    draft.replace(path)


def restrict(checkout):
    for folder, _, files in os.walk(checkout):
        for path in (folder, *(os.path.join(folder, name) for name in files)):
            mode = os.lstat(path).st_mode
            if not stat.S_ISLNK(mode) and mode & 0o022:
                os.chmod(path, stat.S_IMODE(mode) & ~0o022)


def supervise(checkout, home, request):
    command, sha, limit = (request[key] for key in ("command", "sha", "limit"))
    start = time.monotonic()
    code, reason = None, None
    os.umask(0o022)
    try:
        restrict(checkout)
    except OSError as error:
        reason = f"could not remove group and other write access in the runner checkout: {error}"
    environment = os.environ | {"FLEET_RESULT_FILE": str(home / "result.json")}
    environment.pop("FLEET_RERUN_FILES", None)
    if request.get("confirmation"):
        environment["FLEET_RERUN_FILES"] = str(home / (request["id"] + ".files"))
    status = ["git", "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"]
    steps = (["git", "fetch", "--quiet", "origin"],
             ["git", "checkout", "--quiet", "--detach", "--no-overwrite-ignore", sha],
             status, [*command, "--sha", sha])
    with open(home / "log", "wb") as log:
        for number, argv in enumerate(steps if reason is None else ()):
            child = None
            try:
                child = subprocess.Popen(argv, cwd=checkout, env=environment, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE if argv is status else log, stderr=log,
                                         start_new_session=True)
                output, _ = child.communicate(timeout=max(0, limit - (time.monotonic() - start)))
                code = child.returncode
                if output and not code:
                    log.write(output)
                    reason = DIRTY_CHECKOUT
            except subprocess.TimeoutExpired:
                reason = TIME_LIMIT.format(limit // 60)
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
                reason = GIT_FAILED.format(argv[1])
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
        if job:
            (home / (job["id"] + ".files")).unlink(missing_ok=True)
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


def manifest(home, request):
    job = json.loads(read(home / "job.json") or "null")
    if not job or job["id"] != request["id"]:
        offset = request["offset"]
        with (home / (request["id"] + ".files")).open("r+b" if offset else "wb") as file:
            file.seek(offset)
            file.write(base64.b64decode(request["data"]))
    return {}


def history(checkout, request):
    base, sha = request["base"], request["sha"]
    git = ["git", "-C", str(checkout)]
    ancestor = subprocess.run([*git, "merge-base", "--is-ancestor", base, sha], capture_output=True, timeout=30)
    if ancestor.returncode:
        return {"merges": None}
    result = subprocess.run([*git, "log", "--first-parent", "--merges", "--format=%H", "-n", str(request["count"]),
                             "--skip", str(request["skip"]), base + ".." + sha], capture_output=True, timeout=30)
    return {"merges": result.stdout.decode().splitlines() if not result.returncode else None}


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
        supervise(checkout, home, request)
    else:
        with open(home / "gate", "a") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            if action == "page":
                reply = page(home, request)
            elif action == "manifest":
                reply = manifest(home, request)
            elif action == "history":
                reply = history(checkout, request)
            else:
                reply = step(checkout, home, request, launch=action == "step")
            print(json.dumps(reply))


main()
"""
