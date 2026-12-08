# Loop-owned task CI

For projects whose task CI runs on pull requests, open a draft PR without closing keywords before handing off.
Save the PR description as `roadmap/tickets/<n>/pr-body.md`.
After pushing the task branch, record the full commit SHA and next step in
`roadmap/tickets/<n>/progress.md`. Run `fleet done --pushed <sha>` from the
ticket worktree. Fleet checks that the note names the SHA and that GitHub shows
it as the tip of the ticket branch. It releases the coder lease and parks the terminal.
A parked coder uses no Fleet seat and receives no renewal or progress prompts. Repeating
the same completion leaves the round as it is.

On red CI, a FIX verdict or a landing retry, the loop restores the parked
coder's lease and mails it the progress and current findings. The same terminal
can resume while it is live, inside its agent's parking window, below the
350,000-token handoff threshold and eligible for a seat on its original account.
Otherwise the loop closes the terminal before starting a fresh coder. The loop
records how long the coder was parked at wake or cold start, and closes parked
terminals when their window expires or their ticket closes or lands.

Set a window in minutes with `[loop.park_minutes]` in the machine config.
Claude defaults to 55 minutes, Codex to 1,380 minutes, and other agents to zero.
Set an agent's window to zero to disable reuse. Fleet's lifecycle hook reads
context usage from the Claude or Codex provider transcript for the current lease.
A missing session or token reading causes a cold start.

The loop reads task CI for that SHA and branch. Red CI returns to a coder on the same tier
in the same worktree and includes the progress note and failed job errors in
the brief. Three red rounds on the tier put the ticket on the decision list.
Other completed runs that cannot clear CI, such as a cancelled run, put the
ticket on the decision list immediately. An explicit `fleet release` discards
the saved round and requeues the ticket.

Run `fleet done --blocked <reason>` to end the session and put the reason on
the decision list. A coder whose session disappears before `fleet done` can
be restarted in the same round. Tickets using the existing workflow keep
their coder lease until the coder explicitly hands off the round.

## Loop-routed review

Green task CI on the handed-off head starts one reviewer in the saved
worktree on the same host once the coder lease is gone. The reviewer's model differs from the last coder's
model unless no other seat is free, which is the same-model fallback. A UI ticket
skips review: green CI marks it ready to land. The reviewer finishes with
`fleet verdict PUSH|FIX --body-file <file>` to record the verdict. The loop
publishes it and retires the reviewer.

### Review attempts

The loop claims a review after discovery. Before reserving the start, it checks
the same round and request and any outgoing reviewer, then marks the attempt
as starting. The store checks lease ownership at that point and again at bind.
A refused start releases its claim. An uncertain start retries the same request
to recover the worker Orca already started. Coder-started `fleet review` uses
the coder's active lease and its existing review workflow.

### Verdicts

Fleet keeps one canonical verdict per SHA, accepted only from the reviewer lease
reviewing that SHA. It stores the reviewer, the attempt, the tier and the findings.
A submission for any other SHA is kept as evidence and never settles that SHA. A
retry by the same reviewer returns the canonical verdict, including after
retirement. The loop serializes publication and saves the comment URL. A definite
refusal permits a retry. If the outcome is unclear, later ticks look for the
complete verdict in trusted comments. After two minutes without a match, the
round raises a decision and keeps the verdict and reviewer lease. A matching
comment clears that publication hold and lets the loop route the verdict. A
completed legacy verdict already on the issue can settle the same head at CI
handoff. Conflicting comments hold that round for a decision.

### Settlement

The loop retires a reviewer only after Orca confirms it stopped and no saved
answer to its questions is waiting for delivery. A live reviewer gets the answer
first. A dead reviewer with such an answer, or a dead reviewer before its verdict,
is replaced in place on the same head, so the answer reaches the replacement; a
`Needs you` hold linked to that reviewer's answered question allows this, while
operator holds and unanswered links do not. Retirement routes the canonical
verdict once: FIX starts a coder round in the same worktree with `progress.md` and
the findings, and PUSH marks the ticket ready to land. The third FIX round on a
tier goes to the decision list instead.

Every routing step reads the task branch head from GitHub first: reviewer
admission and replacement, binding a reviewer after a slow start, UI clearance,
consuming a verdict at green CI, verdict routing and starting a FIX or CI coder
round. An unavailable head defers the step. A moved head holds the round with one
decision, also while a reviewer lease exists, and keeps the reviewer's custody.

## Landing and cleanup

After PUSH, the loop verifies the reviewed remote head and merges the current
base in the ticket worktree. A clean merge carries the verdict. A conflict starts
one landing coder with the pinned base, conflicting paths and saved progress.
The coder fixes and pushes the branch, then hands it back with `fleet done`.
The loop compares the two ranges and the resulting tree outside the project's
`landing_allow_paths` list. Other changes need task CI and a fresh review.

The loop opens or reuses a draft PR for landing CI. Red landing CI starts a
landing coder with the failed checks. Once the landing head is green, the loop
adds the saved PR body and closing keyword, marks the PR ready and requests
auto-merge for that exact head.

### Same-head PR metadata recheck

A coder can hand back the same head when the failure that opened the CI or
landing round consists only of `PR metadata` failures with completion times, and
the body of the same PR, against the same base and head, was edited afterwards.
Fleet also refuses the handback while another required check is red. A merge
conflict, a cancelled check or any other failed job needs a new head.

Fleet ignores the acknowledged result while GitHub still reports it and waits for
a fresh one. It dispatches no rerun, so the repository's metadata workflow must
run on the PR `edited` event. Landing keeps the PR body from GitHub instead of
`pr-body.md`. It adds a missing closing keyword first and requests auto-merge only
after `PR metadata` passes later than the last body edit.

After a merge, the loop completes the card and removes the ticket's recorded
terminals, advisor checkout, Orca worktrees and branches. Failed removals stay
in the project database for a retry. `fleet cleanup` reads the same records.

## Full-suite runner

A project opts in with `[full_suite]` in `fleet.toml`: `command` (a list of
arguments), `timeout_minutes` (default 60) and `[hosts.wsl]` `checkout`. The
machine config names the paired remote host with `hosts.wsl.environment`. A project
without the table gets no runs. The run is not a required check and blocks nothing.

When the `base_branch` head differs from the last recorded run, the loop starts a
run in the WSL checkout. The checkout is dedicated to the runner: Fleet fetches
`origin`, detaches at the requested commit, checks for local changes, and runs the
command there. A dirty checkout records `not run` and keeps the local changes,
including ignored files that would be overwritten by checkout.
Each project runs one at a time, off the loop thread. Heads that arrive during a run are skipped and
only the newest is run next. A paused loop starts and collects nothing.

Command contract:

- Fleet appends `--sha <full-sha>` and sets `FLEET_RESULT_FILE`.
- Exit 0 is green, 1 is red files and any other code is could-not-run.
- The command writes one JSON object to `FLEET_RESULT_FILE`, listing each file:
  `{"files": [{"path": "...", "status": "pass" | "fail", "error": "first error or null"}]}`.
  Fleet validates every row, including passing files. Other keys are ignored.
  Invalid results and exit codes that disagree with the file are could-not-run.

Tracking keeps the last 50 runs of a project: SHA, start, duration, `pass`, `fail`
or `not run`, the reason, each red file with its first error and the log, saved
under `roadmap/runner/`. A run is `not run` when the host is unreachable, the
checkout is missing or cannot move to the head, or the time limit passes. It is
not retried until the head changes. Tracking reserves the run ID before WSL can
start the command. An expired reservation can collect a completed receipt but
cannot start the command. If no receipt supplies a duration, an expired run records
the elapsed time since reservation. A late receipt cannot add a second outcome.

`fleet runner log [--sha <sha>]` prints the full log. `fleet runner errors [--sha <sha>]`
prints every red file with its full first error. Both default to the last recorded
run and take `--repo`.
