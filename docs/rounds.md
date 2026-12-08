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

A later coder can hand back the same branch head using its existing task CI.
Fleet reads the latest run for the configured workflow, branch and SHA. A green
run returns the round to `ci_green` and an active run returns it to
`ci_pending`. Both preserve the round counts on the current tier and reuse CI
without dispatching a run. A failed run is named in the refusal, subject to the
[PR metadata recheck](#same-head-pr-metadata-recheck). A FIX verdict still
requires a new head.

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

An open ticket's round appears under Needs a decision after more than 15 minutes
without progress if it has no lease, flag, open blocker, pending CI or landing
wait, or planned action. The idle flag clears when the round moves or gets a
lease. A round parked for an operator decision keeps its existing reason.

## Resource custody

A project names each resource that one coder may use at a time in `fleet.toml`:

```toml
[custody.timing-window]
host = "mac"
```

A coder runs `fleet custody take <resource>`. A free resource is granted at once.
Otherwise the coder joins the queue in arrival order, the command prints the holder
and the position and exits 75, and the coder ends its turn. The loop sends a queued
ticket's coder no automated prompt and does not restart it, except to deliver an
operator's answer. `fleet custody release <resource>` passes the resource
to the next ticket in line, and the loop mails that session in the check the release
requests. The mail asks the coder to run `take` again and use the resource only once
that reports it granted. `take` refuses while the loop is paused or the ticket is
closed or on hold, leaving a pending grant intact. The loop restarts a dead coder
with a pending grant even if its ticket is queued for another resource. Repeating
a take or release is safe. A release by any other coder is refused.

A handoff reserves the ticket's holdings and queue positions before fencing the old
session. A successful handoff or promotion carries them to the successor. If a handoff
is abandoned, a confirmed exit clears the old dispatch's entries.
A restart leaves them with the old session until its exit is confirmed,
which clears them and lets the loop mail the next holder. A successor that runs
`take` before that confirmation keeps them. Ending the coder lease, including
`fleet done`, frees what the ticket holds and removes its queue entries.

The orchestrator can change a queue from the project checkout (or with `--project`);
coders and reviewers are refused. `fleet custody order <resource> <issue>...` puts the
named waiters first in that order, keeps the others in their order behind them and leaves
the holder in place. `fleet custody release <resource> --issue <n>` frees the resource
for a holder that cannot release it. If supplied, `--repo` must match the selected project.

A hold older than the resource's `max_minutes` (default 60) raises one Needs a decision
flag that names the holder. Fleet leaves the resource held.

`GET /api/custody?repo=<owner/name>` lists each resource with its host, holder, the
time it was taken and the queue in order. A resource removed from `fleet.toml` while
held or queued stays listed as `retired`: its holder can confirm and release it, its
queue drains, and no new take is accepted.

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

## Issues filed outside Fleet

The loop checks open issues without a Project card against the same ticket lines
as `fleet ticket`. When the named milestone is open, it sets the milestone and
blockers before adding a Todo card. An issue labeled `later` gets a card and
remains on hold. A refusal is logged once per issue per UTC day.
