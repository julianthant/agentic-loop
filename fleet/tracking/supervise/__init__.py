"""Reopen the loop's tab when its checks stop and wake the orchestrator once per red release run."""

import sys
from time import time

from fleet.orca import OrcaError

INTERVAL = 10
LOOP_DOWN_AFTER = 120  # seconds; the page's LOOP_DOWN_AFTER matches
LOOP_TITLE = "fleet loop"
ORCHESTRATOR_TITLE = "orchestrator"
KEEP_WOKEN = 200
KEEP_STALE = 20
RED = {"failure", "timed_out", "startup_failure"}


def outage_to_reopen(loop_result, reopened, now):
    """The outage (last check time, 0 for never) that still needs its one reopen, or None."""
    checked_at = (loop_result or {}).get("checked_at")
    if checked_at is not None and now - checked_at <= LOOP_DOWN_AFTER:
        return None
    outage = checked_at or 0
    return None if outage == reopened else outage


def red_runs(runs, branches):
    """Each release branch whose newest finished push run failed, the same rule as the page's red-CI panel."""
    for branch in branches:
        done = [run for run in runs if run.get("head_branch") == branch and run.get("event") != "pull_request"
                and run.get("status") == "completed" and run.get("conclusion") not in ("cancelled", "skipped")]
        newest = max(done, key=lambda run: run.get("created_at") or "", default=None)
        if newest and newest.get("conclusion") in RED:
            yield branch, newest


def release_list(red, woken):
    """The red runs listed for a decision; a run in woken (ids already sent) is not sent again."""
    return [{"repository": repo, "branch": branch, "run": run["id"], "conclusion": run.get("conclusion"),
             "url": run.get("html_url"), "woken": run["id"] in woken} for repo, branch, run in red]


class Supervisor:
    def __init__(self, checks, poller, projects, orca, *, worktree, loop_command, clock=time, on_stale=None):
        """checks is the accounts store (its check rows hold the records); projects are fleet.toml configs."""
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
            except Exception as error:  # one failed step must not stop the other or the service
                print(f"fleet serve: {step.__name__}: {error}", file=sys.stderr)

    def watch_code(self):
        if self.on_stale is not None:
            self.on_stale()

    def watch_loop(self):
        now = self.clock()
        record = self.checks.check_state("loop_tab")["result"] or {}
        confirmed = record.get("outage") if record.get("terminal") else None
        outage = outage_to_reopen(self.checks.check_state("loop")["result"], confirmed, now)
        if outage is None:
            return
        # Tabs that earlier outages opened may stay titled "fleet loop" after their loop died; never adopt one.
        stale = [*record.get("stale", []), *([record["terminal"]] if record.get("terminal") else [])][-KEEP_STALE:]
        # An unconfirmed earlier open may have made its tab: adopt it instead of opening a second one.
        terminal = self.tab(LOOP_TITLE, skip=stale) if record.get("outage") == outage else None
        if terminal is None:
            self.checks.record_check("loop_tab", {"checked_at": now, "outage": outage, "terminal": None,
                                                  "stale": stale})
            terminal = self.orca.open_terminal(worktree=self.worktree, title=LOOP_TITLE, command=self.loop_command)
        # A check row keeps only a strictly newer result, so the confirmation follows the pending row.
        self.checks.record_check("loop_tab", {"checked_at": now + 0.001, "outage": outage, "terminal": terminal,
                                              "stale": stale})

    def watch_release(self):
        now = self.clock()
        red = []
        for project in self.projects:
            sample = self.poller.snapshot(project["repository"])["runs"]
            if sample.get("stale") or sample.get("data") is None:
                return  # an old sample could wake for a run that is already green
            branches = dict.fromkeys(project[key] for key in ("staging_branch", "production_branch"))
            red += [(project["repository"], branch, run)
                    for branch, run in red_runs(sample["data"].values(), branches)]
        record = self.checks.check_state("release_ci")["result"] or {}
        # Run ids only grow; the newest woken ids are kept so a rerun, even after a green run, sends nothing.
        woken = set(record.get("woken", [])[-KEEP_WOKEN:])
        listed = release_list(red, woken)
        pending = [row for row in listed if not row["woken"]]
        terminal = self.orchestrator() if pending else None
        try:
            for row in pending if terminal else ():
                self.orca.send_text(terminal, f"Red {row['branch']} CI in {row['repository']}: run {row['run']} "
                                              f"{row['conclusion']} {row['url']}. Decide whether to dispatch planners.")
                row["woken"] = True
                woken.add(row["run"])
        finally:
            kept = sorted(woken)[-KEEP_WOKEN:]
            if listed != record.get("red") or kept != record.get("woken", []):
                self.checks.record_check("release_ci", {"checked_at": now, "red": listed, "woken": kept})

    def orchestrator(self):
        try:
            return self.tab(ORCHESTRATOR_TITLE)
        except OrcaError:
            return None

    def tab(self, title, skip=()):
        terminals = self.orca.call("terminal", "list", timeout=10).get("terminals") or []
        return next((row["handle"] for row in terminals
                     if row.get("title") == title and row.get("handle") and row["handle"] not in skip), None)
