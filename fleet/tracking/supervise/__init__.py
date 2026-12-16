import sys
from functools import partial
from time import time

from fleet.loop.mail.registration import NO_ORCHESTRATOR, registration
from fleet.orca import OrcaError
from fleet.orca.adapter import retry_id
from fleet.store.run_breaker import mark_escalated, mark_woken, pending_escalations, pending_wakes
from fleet.tracking.release import matching_pulls, release_heads

INTERVAL = 10
LOOP_DOWN_AFTER = 120
STARTUP_WINDOW = 120
LOOP_TITLE = "fleet loop"
ORCHESTRATOR_TITLE = "orchestrator"
KEEP_WOKEN = 200
KEEP_STALE = 20
RED = {"failure", "timed_out", "startup_failure"}


def outage_to_reopen(loop_result, reopened, now):
    checked_at = (loop_result or {}).get("checked_at")
    if checked_at is not None and now - checked_at <= LOOP_DOWN_AFTER:
        return None
    outage = checked_at or 0
    return None if outage == reopened else outage


def code_change_exit(exit_result, tab_result, loop_result):
    record = exit_result or {}
    exited_at = record.get("exited_at")
    if record.get("reason") != "code" or not isinstance(exited_at, (int, float)):
        return None
    if (tab_result or {}).get("restarted_exit") == exited_at:
        return None
    checked_at = (loop_result or {}).get("checked_at")
    if checked_at is not None and checked_at > exited_at:
        return None
    return exited_at


def restarted_mark(record, code_exit):
    if code_exit is not None:
        return code_exit
    return (record or {}).get("restarted_exit")


def red_runs(runs, branches):
    for branch in branches:
        done = [run for run in runs if run.get("head_branch") == branch and run.get("event") != "pull_request"
                and run.get("status") == "completed" and run.get("conclusion") not in ("cancelled", "skipped")]
        newest = max(done, key=lambda run: run.get("created_at") or "", default=None)
        if newest and newest.get("conclusion") in RED:
            yield branch, newest


def red_pull_runs(runs, heads, workflows):
    newest = {}
    for run in runs:
        workflow = str(run.get("path") or "").split("@")[0].rsplit("/", 1)[-1]
        if (run.get("event") != "pull_request" or workflow not in workflows or run.get("status") != "completed"
                or run.get("conclusion") in ("cancelled", "skipped")):
            continue
        for number, base in matching_pulls(run, heads):
            key = number, base, workflow
            if key not in newest or (run.get("created_at") or "") > (newest[key].get("created_at") or ""):
                newest[key] = run
    alerts = {}
    for (number, base, _), run in sorted(newest.items(), key=lambda item: item[1].get("created_at") or ""):
        if run.get("conclusion") in RED:
            alerts.setdefault((number, base, run.get("head_sha"), run.get("run_attempt")), run)
    for (number, base, sha, attempt), run in alerts.items():
        yield number, base, f"{number}@{sha}/{attempt}", run


def pull_list(red, woken):
    return [{"repository": repo, "pull": number, "branch": base, "key": key, "run": run["id"],
             "conclusion": run.get("conclusion"), "url": run.get("html_url"), "woken": f"{repo}#{key}" in woken}
            for repo, number, base, key, run in red]


def release_list(red, woken):
    return [{"repository": repo, "branch": branch, "run": run["id"], "conclusion": run.get("conclusion"),
             "url": run.get("html_url"), "woken": run["id"] in woken} for repo, branch, run in red]


def tab(orca, title, skip=()):
    return next((row["handle"] for row in _terminals(orca)
                 if row.get("title") == title and row.get("handle") and row["handle"] not in skip), None)


def listed(orca, handle):
    return bool(handle) and any(row.get("handle") == handle and row.get("connected") is not False
                                for row in _terminals(orca))


def _terminals(orca):
    return orca.call("terminal", "list", timeout=10).get("terminals") or []


def orchestrator(orca, accounts=None):
    if accounts is not None and (terminal := registration(accounts).get("terminal")):
        return terminal
    try:
        return tab(orca, ORCHESTRATOR_TITLE)
    except OrcaError:
        return None


class RunnerWakeError(Exception):
    pass


def not_run_alert(repository, row):
    return (f"Red full-suite run in {repository}: it has not run {row['count']} times in a row: {row['reason']}. "
            f"Runs {row['first']} at {row['first_sha']} and {row['latest']} at {row['sha']}. "
            "See Needs a decision.")


def backlog_count(rows, noun):
    older = len(rows) - 1
    return f" Covers {older} older {noun}{'s' if older != 1 else ''}." if older else ""


def wake_runner_trips(orca, repository, database, accounts):
    wakes = []
    if trips := pending_wakes(database):
        row = trips[-1]
        message = f"Full-suite circuit breaker in {repository}: {row['reason']}. Run {row['id']} at {row['sha']}."
        wakes.append((f"fleet-runner-wake:{repository}:{row['id']}", message + backlog_count(trips, "trip"),
                      partial(mark_woken, database, trips)))
    if alerts := pending_escalations(database):
        row = alerts[-1]
        message = not_run_alert(repository, row) + backlog_count(alerts, "escalation")
        wakes.append((f"fleet-runner-escalation:{repository}:{row['id']}", message,
                      partial(mark_escalated, database, alerts)))
    terminal = registration(accounts).get("terminal") if wakes else None
    failure, undelivered = None, 0
    for request_key, message, settle in wakes:
        request = retry_id(request_key)
        try:
            status = orca.call("orchestration", "request-show", "--request", request, "--full")
            receipt = (status.get("receipt") or {}) if (
                status.get("state") == "completed" and status.get("method") == "terminal.send") else {}
            if (receipt.get("send") or {}).get("accepted") is not True:
                if not terminal:
                    undelivered += 1
                    continue
                receipt = orca.call("terminal", "send", "--terminal", terminal, "--text", message, "--enter",
                                    "--retry-request", request)
                if (receipt.get("send") or {}).get("accepted") is not True:
                    raise OrcaError("Orca did not accept the runner wake")
        except (OrcaError, TimeoutError) as error:
            failure = failure or error
        else:
            settle()
    if failure:
        raise failure
    if undelivered:
        raise RunnerWakeError(f"{NO_ORCHESTRATOR}; {undelivered} wake{'s' if undelivered != 1 else ''} pending")


class Supervisor:
    def __init__(self, checks, poller, projects, orca, *, worktree, loop_command, clock=time, on_stale=None):
        self.checks = checks
        self.poller = poller
        self.projects = projects
        self.orca = orca
        self.worktree = worktree
        self.loop_command = loop_command
        self.clock = clock
        self.on_stale = on_stale

    def run(self, stop):
        while True:
            self.tick()
            if stop.wait(INTERVAL):
                return

    def tick(self):
        for step in (self.watch_loop, self.watch_release, self.watch_code):
            try:
                step()
            except Exception as error:
                print(f"fleet serve: {step.__name__}: {error}", file=sys.stderr)

    def watch_code(self):
        if self.on_stale is not None:
            self.on_stale()

    def watch_loop(self):
        from fleet.tracking.supervise.code import LOOP_EXIT
        now = self.clock()
        record = self.checks.check_state("loop_tab")["result"] or {}
        loop_result = self.checks.check_state("loop")["result"]
        exit_result = self.checks.check_state(LOOP_EXIT)["result"] or {}
        confirmed = record.get("outage") if record.get("terminal") else None
        code_exit = code_change_exit(exit_result, record, loop_result)
        outage = code_exit if code_exit is not None else outage_to_reopen(loop_result, confirmed, now)
        if outage is None:
            self._note_reload_failure(now)
            return
        previous = record.get("terminal")
        if code_exit is not None and self._reuse_exited_loop(exit_result.get("terminal"), now, record, code_exit):
            return
        mark = restarted_mark(record, code_exit)
        stale = [*record.get("stale", []), *([previous] if previous else [])][-KEEP_STALE:]
        terminal = tab(self.orca, LOOP_TITLE, skip=stale) if record.get("outage") == outage else None
        if terminal == exit_result.get("terminal"):
            terminal = None
        replaced = record.get("close") or (exit_result.get("terminal") if code_exit is not None else None) or previous
        if terminal is None:
            self._record_loop_tab(now, outage, None, stale, mark, close=replaced)
            try:
                terminal = self.orca.open_terminal(worktree=self.worktree, title=LOOP_TITLE, command=self.loop_command)
            except Exception as error:
                self._note_reload_failure(now, error)
                raise
        self._record_loop_tab(now + 0.001, outage, terminal, stale, mark)
        if code_exit is not None:
            self._log_restart_gap(now, code_exit)
        self._close_replaced(replaced, terminal)

    def _reuse_exited_loop(self, terminal, now, record, exited_at):
        if not listed(self.orca, terminal):
            return False
        try:
            self.orca.send_text(terminal, self.loop_command)
        except Exception:
            return False
        self._record_loop_tab(now, exited_at, terminal, record.get("stale") or [], restarted_mark(record, exited_at))
        self._log_restart_gap(now, exited_at)
        return True

    def _record_loop_tab(self, at, outage, terminal, stale, restarted_exit, close=None):
        body = {"checked_at": at, "outage": outage, "terminal": terminal, "stale": list(stale), "close": close}
        if restarted_exit is not None:
            body["restarted_exit"] = restarted_exit
        self.checks.record_check("loop_tab", body)

    def _log_restart_gap(self, now, exited_at):
        gap = max(0, now - exited_at)
        print(f"fleet serve: the loop exited for a code change; starting its replacement {gap:.0f}s after that exit",
              file=sys.stderr)

    def _close_replaced(self, previous, terminal):
        if not previous or previous == terminal:
            return
        try:
            from fleet.loop.run.ownership import guarded_close
            guarded_close(self.orca, previous, accounts=self.checks)
        except Exception as error:
            print(f"fleet serve: watch_loop: {error}", file=sys.stderr)

    def _note_reload_failure(self, now, error=None):
        from fleet.tracking.supervise.code import (
            note_failed_start, recorded_code, remember_start_wake, replacement_failure, wake_is_pending)
        code = recorded_code(self.checks)
        if error is None:
            error = replacement_failure(self.checks, now, STARTUP_WINDOW, LOOP_DOWN_AFTER)
        elif not code["stale"] or not code["head"]:
            return
        if not error or not code["head"]:
            return
        failure = note_failed_start(self.checks, code["head"], error, now)
        if wake_is_pending(failure) and self._wake_start_failure(failure):
            remember_start_wake(self.checks, code["head"])

    def _wake_start_failure(self, failure):
        terminal = orchestrator(self.orca, self.checks)
        if not terminal:
            return False
        try:
            self.orca.send_text(terminal,
                                f"Fleet loop failed to start on {failure['target']}: {failure['error']}")
        except (OrcaError, TimeoutError, OSError):
            return False
        return True

    def watch_release(self):
        now = self.clock()
        red, pulls = [], []
        unavailable = set()
        for project in self.projects:
            snapshot = self.poller.snapshot(project["repository"])
            sample = snapshot["runs"]
            if sample.get("stale") or sample.get("data") is None:
                return
            branches = dict.fromkeys(project[key] for key in ("staging_branch", "production_branch"))
            red += [(project["repository"], branch, run)
                    for branch, run in red_runs(sample["data"].values(), branches)]
            workflows = project.get("release_workflow")
            if isinstance(workflows, list) and len(workflows) > 1:
                current = snapshot["pulls"]
                if current.get("stale") or current.get("error") or current.get("data") is None:
                    unavailable.add(project["repository"])
                    continue
                heads = release_heads(current["data"], branches)
                pulls += [(project["repository"], *row)
                          for row in red_pull_runs(sample["data"].values(), heads, workflows)]
        record = self.checks.check_state("release_ci")["result"] or {}
        woken = set(record.get("woken", [])[-KEEP_WOKEN:])
        pull_woken = list(record.get("pull_woken", []))
        listed = release_list(red, woken)
        pull_listed = pull_list(pulls, set(pull_woken))
        pending = [row for row in listed + pull_listed if not row["woken"]]
        pull_listed.extend(row for row in record.get("pulls", []) if row["repository"] in unavailable)
        terminal = orchestrator(self.orca, self.checks) if pending else None
        try:
            for row in pending if terminal else ():
                where = f"pull request #{row['pull']} into {row['branch']}" if "pull" in row else row["branch"]
                self.orca.send_text(terminal, f"Red {where} CI in {row['repository']}: run {row['run']} "
                                              f"{row['conclusion']} {row['url']}. Decide whether to dispatch planners.")
                row["woken"] = True
                if "pull" in row:
                    pull_woken.append(f"{row['repository']}#{row['key']}")
                else:
                    woken.add(row["run"])
        finally:
            kept = sorted(woken)[-KEEP_WOKEN:]
            active = {f"{row['repository']}#{row['key']}" for row in pull_listed}
            history = [key for key in pull_woken if key not in active][-KEEP_WOKEN:]
            pull_kept = history + [key for key in pull_woken if key in active]
            if (listed != record.get("red") or kept != record.get("woken", [])
                    or pull_listed != record.get("pulls", []) or pull_kept != record.get("pull_woken", [])):
                self.checks.record_check("release_ci", {"checked_at": now, "red": listed, "woken": kept,
                                                        "pulls": pull_listed, "pull_woken": pull_kept})
