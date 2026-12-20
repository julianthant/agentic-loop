# Loop-owned task CI

For projects whose task CI runs on pull requests, open a draft PR without closing keywords before handing off.
Save the PR description as `roadmap/tickets/<n>/pr-body.md`.
After pushing, record the full SHA and next step in `roadmap/tickets/<n>/progress.md`. Run `fleet done --pushed <sha>` from the ticket worktree.
Fleet checks that the note names the SHA and GitHub shows it at the ticket branch tip, then releases the coder lease and parks the terminal.

When the ticket's `Owned paths:` line is a comma-separated list of pathspecs (each may sit in
backticks; `none` owns nothing), `fleet done --pushed` fetches the base branch and lists the paths
the pushed commit changes since its merge base with it, renames as both paths. A path outside the
owned list and the project's `tickets.always_allowed` must be named in `pr-body.md`, with the reason it
had to change; otherwise the command refuses and names each path. Pathspecs use git's glob form: a
directory covers everything under it, `*` stays inside one folder and `**/` crosses folders. A line
in prose skips the check with a notice. A changed path that matches the project's
`tickets.name_in_pr_body` must be named in `pr-body.md` whatever the ticket owns, so baseline and
exception edits are listed for review; this check runs for every ticket. An [investigation](tickets.md#investigations-and-follow-ups)
pushes nothing without a follow-up grant, and with one it may change only the granted paths.

An acceptance item that needs posted proof ends with `(evidence: <name>)`, and a trusted `Ruling:`
comment can add a name the same way. `fleet done --pushed` reads the issue fresh and refuses until each
name has a trusted issue comment whose first line is `Evidence: <name>` and that names the pushed commit,
or a commit with the same tree, by at least ten hex characters. The refusal lists the missing names.
Landing-gate proof is not an evidence item; the gate round posts it as a trusted comment whose first line is `Evidence: <gate>` and that names the landing head, by the same rule, and that comment clears every gate except those in `[tickets] person_gates`, which need a `Ruling:`. `fleet done --pushed` also refuses a head with no net change against `origin/<base_branch>`, naming base and head, and refuses until a `## Ruling map` section of `progress.md` maps each acceptance item and each trusted `Ruling:` comment created or updated since the last recorded successful `fleet done --pushed` handback in `## Journal` (or every trusted `Ruling:` comment when no successful handback marker exists), counted from 1 in issue order across all trusted rulings, with one `- Acceptance <n>: <target>` or `- Ruling <n>: <target>` line, where a target is a commit on the pushed branch (ten or more hex characters; existing commits on the branch remain valid) or an evidence link; the refusal names each unmapped item with its text or comment link. Only a successful `fleet done --pushed` records the `- <UTC timestamp with seconds> Done (pushed): <sha>` marker in `## Journal`; `--blocked`, `--prepare-metadata` and failed attempts do not advance it.
A parked coder uses no Fleet seat and receives no renewal or progress prompts. Repeating the same completion leaves the round unchanged.

Each coder `fleet track`, and each `fleet lease update --note <text>`, appends one dated line to the `## Journal` section of `progress.md`, and a successful `fleet done --pushed <sha>` records its handback marker there. Every coder brief (including fresh starts) summarizes standing trusted rulings (retaining applicable older rulings even when they need no new map) and acceptance status from `## Ruling map` (leaving unmapped, unverified or prose-only acceptance explicitly unknown) before it points at `progress.md`, while preserving the newer-than-`progress.md` ruling override; restarted, handed-off, promoted and cold-started briefs also list the last 12 journal lines, the branch's commits beyond `origin/<base_branch>` and whether the worktree has uncommitted changes, so the coder continues from the journal's last line. A coder runs `fleet handoff` without `--file` to hand off from the journal. Fresh starts and handoffs require a verified destination HEAD. For a handoff, Fleet first confirms the previous coder stopped on its own host.
Fleet saves HEAD before launch and records it with the lease. If verification fails, check the destination checkout and retry.
Replays reuse the saved commit, and parked coders keep their original base.

On red CI, a FIX verdict or a landing retry, the loop restores the parked coder's lease and mails it the progress and current findings.
The terminal can resume while live, within its agent's parking window, below the 350,000-token handoff threshold and eligible for a seat on its original account.
Otherwise the loop closes the terminal before starting a fresh coder. It records the time parked at wake or cold start.
The loop closes parked terminals when their window expires or their ticket closes or lands.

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
the brief. Three red rounds on the tier start the [failure ladder](failure-ladder.md).
Other completed runs that cannot clear CI, such as a cancelled run, put the
ticket on the decision list immediately. An explicit `fleet release` discards
the saved round and requeues the ticket. The release record names one rule, adopt:
a later round on that same head reuses the stored canonical verdict, so a PUSH is
ready to land and a FIX returns to the FIX path without counting that earlier routing
again. A different head starts a new review.

Save the continuation point in `progress.md` and run `fleet done --blocked "Waiting on: issue:<n>"`
when a round discovers a dependency. `ticket:<n>` also works. Fleet releases the coder lease,
links each confirmed open dependency in GitHub and sets the card to Waiting with the blocker in Step.
Once the blockers close, a coder resumes from the saved progress in the same worktree. A selected ticket whose only worktree is gone but whose open draft pull request is saved as its resume head starts in a new worktree on that exact branch at that head: Fleet creates it from `origin/<branch>` with the pull request linked, so Orca reuses the branch name instead of allocating `<branch>-2`, and the coder's pushes continue the same pull request.
The roadmap shows dependency waits, seat waits and custody queues as Waiting. Operator waits appear as Needs you.

After resolving an operator wait, link the open blocker in the same repository. From the project checkout
in a [private operator shell](#resource-custody), supply the exact saved `round.blocked` text and blocker number.
For example, run `fleet redirect-wait 42 --expected "Waiting on: operator to choose a window" --dependency 57`.
The receipt is `{"issue": 42, "blocked": "Waiting on: issue:57", "changed": true}`. Repeat after a lost reply.
`changed: false` means the round already waits on that dependency. Fleet rechecks both issues and the link.
If the linked blocker has already closed as completed, add `--completed`. Fleet then requires one closed link, a completed
issue with a closure time and, when the round saved a head, the same branch head. It reads GitHub twice, four seconds apart. It refuses an open, reopened or not planned blocker.
Other open blockers still hold the ticket. If the loop resumed the round before a retry, the retry is refused and changes nothing.
A changed hold, lease, claim, pending start, release or open question prevents the redirect.
The next loop check updates the card and retires the old decision. Counters and evidence survive. Any gate still requires proof.

Other `fleet done --blocked` reasons can put the round on the decision list; a parked operator wait leaves it on the wait clock below. Once Orca confirms that a coder exited before `fleet done`, the next check restarts it in the same round. An open operator question defers restart until the answer arrives.
The loop prompts a coder once when its turn ends and restarts it after 15 idle minutes since the prompt, last turn event and last lease renewal. An overdue tool triggers a restart after 15 quiet minutes from the single interrupt attempt, even if Orca refuses it or the worker has no Dispatch.
A live coder's wait has a clock, set in minutes by `[loop] wait_minutes` in the machine config (default 30; 0 turns it off). When the coder's oldest unanswered question, or its recorded `Waiting on: operator` step (or another person wait: orchestrator, approval, ruling, permission or a request to decide), is older than that, the loop mails the coder once: no answer arrived in N minutes, proceed on your own recommendation, record the decision and its reason in `progress.md`, and ask again only for a sign-in, a live run on real data, a production release or a preview a person must look at. The loop then settles each overdue question of that coder with the logged reason `no answer in N minutes; the coder proceeds on its own recommendation`, so it leaves `/api/decisions`, and the wait no longer shields the coder: the mail counts as its prompt, and after 15 quiet minutes the coder restarts. A replacement that inherits the step gets its own mail, and so does each later wait. A question or wait that names `operator sign-in`, `operator live run`, `operator production release` or `operator preview` has no clock. Neither has a coder whose step or round waits on an issue or ticket, CI, review, the base or a custody queue, a held ticket, an exited coder, or a coder whose answer is on its way. The mail's Orca request names the session and the question or step, so a retry or a loop restart sends nothing twice, and a paused loop sends nothing. A later ruling still wakes the coder, and the wait stays in the operator's list until the coder records its next step.
A round parked with `fleet done --blocked "Waiting on: operator ..."` (or another person wait) has no coder to mail, so the clock acts on the round instead. When the wait is older than `[loop] wait_minutes`, has no coder lease and names no person-only case, issue or ticket, the loop clears it and starts one coder round through the dependency-resume path, in the same worktree, from `progress.md` and its journal. That round's brief says: no answer arrived in N minutes; proceed on your own recommendation and record the decision and its reason in `progress.md`; a step an earlier ruling reserved for the operator is yours unless it is a sign-in, a live run on real data, a production release or an operator preview; if the ticket cannot be done as written, end it with a clean report. The clock restarts each parked wait once. If that round parks on an operator wait again before it pushes, the loop leaves it on the operator's list with both wait texts and starts nothing. The clearance is stored under the request `fleet:<repo>#<issue>:wait-clock:<dispatch>:<parked at>`, so a retry or a loop restart starts one round. Held tickets, a paused loop and `wait_minutes = 0` start nothing.
The loop leaves live coders queued for custody alone, and coders waiting on an open question alone until that clock runs out. Tickets using the existing workflow keep their coder lease until explicit handoff. A trusted `Ruling:` comment posted after a live coder recorded `Waiting on: operator` wakes it once. When the wait has a question, its step names a message ID or the ruling names another of the session's questions, a ruling that names message IDs must name only the wait's question. A ruling posted before the wait counts only when it names the wait's question and no other message ID, such as `Ruling: proceed with msg_1a2b.` The wait's question is the one its step names, as in `Waiting on: operator for msg_1a2b`, or, when the step names none, the last one that session sent with `fleet ask` that is not answered or passed over. The ID of a copy forwarded to an orchestrator before Fleet stopped forwarding still works in both places. A step that names several or unknown IDs takes no ruling at all and stays in the operator's list until the coder records a step that names one of its own questions or none; a replacement must do this when it inherits a wait that names its predecessor's question. Recording a wait passes over the session's questions older than its own, so a later wait must name them, and cancels a ruling prompt that was queued but not sent; post a new ruling to wake the coder. The operator's list shows the question's ID beside the wait. Any other early ruling leaves the wait in that list: post it again, or post one that names the question. A coder that tracks a step not starting with `Waiting on:` after an answer has resumed, so a later wait must name those questions too. While a question is still open on the operator's list, the prompt waits for the answer or the wait clock.

On restart or account switch, Fleet confirms the old coder stopped, checks the destination branch and saves its HEAD in the launch reservation, even across hosts. If verification fails, restore access to the ticket checkout and retry.
A retry of an issued launch reuses its saved commit. Lease transfer records the commit and pending environment publication together, so publication can resume without launching another coder.

After more than 15 minutes without progress, `/api/loop` flags an open round with no lease, flag, open blocker,
pending CI or landing wait, or planned action. Moving or leasing the round clears the flag. Operator waits keep their reason.

## Resource custody

In `fleet.toml`, give each resource a table such as `[custody.timing-window]` with `host = "mac"`. By default `quiet_start` is `false`.

An Orca launch identifies the host context. It proves neither worker assignment nor operator authority. A title or claimed role grants no access.
Run `redirect-wait`, `force-land`, `batch add-pr`, `landing drain` and `landing switch` in a private operator shell outside Orca.
Fleet refuses these commands before relay on any worker role, issue or dispatch marker or an Orca launch. Coders and reviewers can still read `landing status`.

Set `FLEET_OPERATOR_TOKEN` only in the operator's private shell, never in a shared profile. Use a random token (for example, 32 random bytes in hex) distinct from `FLEET_API_TOKEN`.
If operator authentication is unconfigured, give `fleet serve` or `fleet install` only the token's lowercase SHA-256 hex digest as `FLEET_OPERATOR_TOKEN_SHA256` (hash the token text without a newline). Restart tracking after changes.
Without this digest tracking refuses operator writes. For a missing, shared or invalid token, check the private shell. Keep the usual API token and use an encrypted connection off host.

From the project checkout or with `--project`, run `fleet custody take <resource> --operator --reason "Measure startup"` outside a worker session. Tracking grants custody without a lease or queues the operator in arrival order (exit 75).
Repeat the command until granted. There is no coder mail. Retries preserve the original reason and grant time. `GET /api/custody` shows `owner: "operator"`, a null issue and the reason. Use a reason safe to share.
At the budget, Fleet raises a decision and keeps the hold. Run `fleet custody release <resource> --operator` to grant the next waiter.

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

Both quiet modes hold fresh automatic coder and reviewer starts across projects on the resource's host.
Other hosts, running sessions, prompts, wakes and replacements for existing leases continue.
Each promotion gets a new hold and budget, both timed from the grant.

- `quiet_start = "release"` holds starts until release or budget expiry (`max_minutes`, default 60), whichever comes first.
  `fleet custody started` leaves the hold intact. Budget expiry allows starts while the holder keeps custody.
- `quiet_start = true` holds starts until the first of measurement start, release or 20 minutes.
  Mark measurement start with `fleet custody started <resource>` (add `--operator` for operator grants). Repeating it is safe.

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

The grant names the hold's budget in minutes, and so does the mail that tells the
next coder to take the resource before using it. The budget is
`custody.<name>.max_minutes` when that value is a finite number greater than zero,
and 60 minutes otherwise. A repeated `fleet custody take` by the holder prints the
minutes elapsed and the minutes left, or the minutes over once the budget has passed,
and stays safe to repeat. The loop mails that holder once before the budget ends,
telling it to release with `fleet custody release` or to ask for more time with
`fleet ask`. A minute check warns a hold it sees while time remains, including about
a minute before a longer budget. The warning and the overdue decision can arrive up
to one check late. A reminder that runs at or after the budget is
not sent. A later hold can be mailed again. At the budget, the loop raises one decision whose reason names the elapsed
time and the budget, including when the holder releases before that check. A later check does not raise it again.
Fleet leaves the resource held. A promotion's mail tells the coder to take the resource before any warning for that hold.

`GET /api/custody?repo=<owner/name>` lists each resource with its host, holder, the
time it was taken and the queue in order. A resource removed from `fleet.toml` while
held or queued stays listed as `retired`: its holder can confirm and release it, its
queue drains, and no new take is accepted. The roadmap page shows the same list as a
Custody panel, absent for a project with no resources, and marks a hold older than two
hours in amber.

## Loop-routed review

Green task CI on the handed-off head starts one reviewer in the saved worktree on the same host once the coder lease is gone. The reviewer's model differs from the last coder's model unless no other seat is free, which is the same-model fallback. A UI ticket gets a reviewer the same way, on the tier's Claude routes; its brief loads the `ui-review` skill and asks it to judge the interface as rendered, through the project's own preview or screenshot instructions and read-only, and the coder's recorded decisions. With `ui_review = false` under `[tickets]` in `fleet.toml`, green CI marks a UI ticket ready to land instead. The reviewer finishes with `fleet verdict PUSH|FIX --body-file <file>` to record the verdict. The loop publishes it and retires the reviewer.

### Review attempts

The loop claims a review after discovery. Before reserving the start, it checks the same round and request and any outgoing reviewer, then marks the attempt as starting. The store checks lease ownership at that point and again at bind. A refused start releases its claim. An uncertain start retries the same request to recover the worker Orca already started. Coder-started `fleet review` uses the coder's active lease and its existing review workflow.

After three reviewers for one head exit without a verdict, the loop releases the proven-dead lease and holds the round on the decision list instead of starting another. An unproven exit keeps the lease. `fleet release` also removes the ticket's loop review attempt. While that attempt's start has no proven outcome, the release refuses to finish. The loop settles the start, and rerunning the same release request finishes it.

### Verdicts

Fleet keeps one canonical verdict per SHA, accepted only from the reviewer lease
reviewing that SHA. It stores the reviewer, the attempt, the tier and the findings.
A submission for any other SHA is kept as evidence and never settles that SHA. A
retry by the same reviewer returns the canonical verdict, including after
retirement. The loop serializes publication and saves the comment URL. A definite
refusal permits a retry. If the outcome is unclear, later ticks look for the
complete verdict in trusted comments, ignoring its [signature](comment-signatures.md). After two minutes without a match, the
round raises a decision and keeps the verdict and reviewer lease. A matching
comment clears that publication hold and lets the loop route the verdict. A
completed legacy verdict already on the issue can settle the same head at CI
handoff. Conflicting comments hold that round for a decision.

### Settlement

The loop retires a reviewer only after Orca confirms it stopped and no saved
answer to its questions is waiting for delivery. The loop reuses the saved exit
confirmation across restarts and when the reviewer's host is unavailable.
Settlement failures appear in the loop's actions and are retried with backoff.
The loop log includes the exception class and any allowlisted error message on the failed action line.
A live reviewer gets the answer first. The loop replaces a dead reviewer with
such an answer, or a dead reviewer before its verdict, in place on the same head
so the replacement can receive the answer. A live reviewer whose session runs a
model other than its route counts as dead too, while fewer than three reviewers
have run on the head: the loop records that its account does not serve the model,
stops it and seats the replacement on another account (see
[model drift](replacements.md#model-drift)). A `Needs you` hold linked to the
reviewer's answered question allows this. Operator holds and unanswered links
block replacement. Retirement routes the canonical
verdict once: FIX starts a coder round in the same worktree with `progress.md` and
the findings, and PUSH marks the ticket ready to land. The third FIX round on a
tier starts the [failure ladder](failure-ladder.md) instead.

Every routing step reads the task branch head from GitHub first: reviewer admission and replacement, binding a reviewer after a slow start, UI clearance, consuming a verdict at green CI, verdict routing and starting a FIX or CI coder round. An unavailable head defers the step. A moved head holds the round with one decision, also while a reviewer lease exists, and keeps the reviewer's custody.

## Landing and cleanup

After PUSH, the loop verifies the reviewed remote head. It takes the project's only landing slot in one transaction before merging the current base in the ticket worktree.
The holder keeps the slot until GitHub confirms the PR merge. Other tickets wait in `push` without an idle flag and take the slot in the order they became ready.
Red CI, conflicts, gates, a moved head, holds, other blocks and round closure release the slot. Existing `landing` rounds without a slot finish as before.
If the base moves, the holder returns to `push` with the slot. A clean merge carries the verdict. In this repository, Git’s union driver keeps parallel additions to `CHANGELOG.md`, though entries can interleave.

A conflict starts one coder with the pinned base, conflicting paths and saved progress. The coder fixes the conflict, pushes and runs `fleet done`. The loop compares both ranges and the resulting tree. Changes outside `landing_allow_paths` require task CI and fresh review.

The loop opens or updates the draft PR with the saved body and closing keyword before pushing the landing head. Red landing CI starts a landing coder with the failed checks. A round whose failing checks all fail on the merged
base [parks as `Waiting on: base`](base-red.md) without counting. One coder resumes when a newer base passes each exact workflow file and job name once. Missing, duplicate or unfinished matches cannot prove failure or recovery.
The loop requests auto-merge for the exact head and GitHub enforces required checks.

### Operator approval before auto-merge

Set `operator_approval_paths = [".github/", "scripts/ci/", "scripts/test/ci-files.ts"]` at the top level of `fleet.toml`. Paths are literal and repository-relative. Omit the setting or use an empty list to leave landing unchanged.
If the PR changes a listed file or directory, Fleet keeps it in draft, shows `waiting: operator approval` on the round and raises one decision. Fleet rechecks automatically.
An owner, member or collaborator records approval on the issue with `Ruling: operator approved <sha>.` on the first line. Use the landing SHA or a unique prefix of at least seven hex digits.
Approval of an earlier head carries only for a byte-identical protected diff. Fleet compares each head against its merge base with the landing base using paths, modes and full old and new Git object IDs. Changes elsewhere do not invalidate approval.

### Same-head PR metadata recheck

In a task CI round only, a coder can hand back the same head after editing the same PR on the same base if only `PR metadata` failed, all failures have completion times before the edit, and no other required check is red. Fleet waits for a fresh PR `edited` run and keeps the GitHub body, adding a missing closing keyword.

### Failed metadata during landing

A failed required `PR metadata` check on the landing head opens a counted landing round with the run link and available errors. Fleet waits while a metadata run on that SHA is queued or in progress. GitHub decides whether the check passes, including after partial reruns.

Correct `roadmap/tickets/<n>/pr-body.md`, verify it with `names:check --closing-line`, then run `fleet done --prepare-metadata`.
Fleet refuses an unchanged title and body. Preparation publishes the file over any hand edits and confirms it on GitHub.
Retry after a readback failure to confirm an existing write. After confirmation, push one empty commit, record its SHA in
`progress.md` and run `fleet done --pushed <new sha>`. Handback requires successful preparation for this round. The workflow
must run on PR synchronization. Fleet carries green task CI and approval across the empty commit only when tree SHAs match.
A changed tree needs fresh task CI and review. A tree fix such as a test-only commit needs no preparation: push it on top of
the failed head and run `fleet done --pushed <new sha>`; Fleet accepts a remote head that descends from it with a changed tree, drops the metadata round and queues fresh task CI and review.

After a merge, the loop completes the card and removes the ticket's recorded
terminals, advisor checkout, Orca worktrees and branches. Failed removals stay
in the project database for a retry. `fleet cleanup` reads the same records.
See [closed ticket retries](closed-cleanup.md) for ownership records left after a batch merge.

## Full-suite runner

A project opts in with `[full_suite]` in `fleet.toml`: `command` (a list of
arguments), `timeout_minutes` (default 60) and `[hosts.wsl]` `checkout`. The
machine config names the paired remote host with `hosts.wsl.environment`. A project
without the table gets no runs. The run is not a required check and blocks nothing.

When the `base_branch` head differs from the last recorded run, the loop starts a
run in the WSL checkout. The checkout is dedicated to the runner: Fleet removes group
and other write access from its files and folders, fetches `origin`, detaches at the
requested commit, checks for local changes, and runs the command there with umask 022, so
projects that refuse group-writable paths pass on hosts whose default umask is 002. A dirty checkout records `not run` and keeps the local changes,
including ignored files that would be overwritten by checkout.
Each project runs one at a time, off the loop thread. Heads that arrive during a run are skipped and
only the newest is run next. A paused loop starts and collects nothing.

Command contract:

- Fleet appends `--sha <full-sha>` and sets `FLEET_RESULT_FILE`.
- Exit 0 is green, 1 is red files and any other code is could-not-run.
- The command writes one JSON object to `FLEET_RESULT_FILE`, listing each file:
  `{"files": [{"path": "...", "status": "pass" | "fail", "error": "first error or null"}]}`.
  Fleet validates every row, including passing files. When a path appears more than once,
  a failure takes precedence and Fleet keeps the first failing row's error. Other keys are ignored.
  Invalid results and exit codes that disagree with the file are could-not-run.

Tracking keeps the last 50 runs of a project: SHA, start, duration, `pass`, `fail`
or `not run`, the reason, each red file with its first error and the log, saved
under `roadmap/runner/`. A run is `not run` when the host is unreachable, the
checkout is missing or cannot move to the head, or the time limit passes. It is
not retried until the head changes. Tracking reserves the run ID before WSL can
start the command. An expired reservation can collect a completed receipt but
cannot start the command. If no receipt supplies a duration, an expired run records
the elapsed time since reservation. A late receipt cannot add a second outcome.

Each call to the WSL host returns a framed receipt through a paired Orca terminal.
Without a cursor, `orca terminal read` returns only the newest 32 KB or so and reports
`limited`, so Fleet reads the receipt from cursor 0 in pages. Orca retains 2000 lines of
a terminal, so the host serves the result and log in 48 KB pages, which fit in one
receipt even when the content does not compress.

Tracking compares the initial file results with the settled failures from the latest
completed suite run. A passing file that was red is newly green. A failure that was
already confirmed or still red is still red. The other failures are newly red,
including all failures on a project's first run. Flaky or unconfirmed failures
can be newly red again. A missing file shows no recovery. A `not run` suite creates
no groups and leaves the comparison base intact, even after the base ages out of the run list.

When files are newly red, Fleet runs the same command once at the same SHA
before publishing the comparison. For that invocation only, `FLEET_RERUN_FILES`
points to a JSON array of the newly red paths. A command supporting file
selection reads that file and reports a status for each requested path using
the same result and exit-code contract. A command without file selection can
ignore it and rerun the full suite once. Fleet uses only the requested files
from that result.

`GET /api/runner?repo=<owner/name>` returns each run's `comparison` with
`base_sha`, `newly_red`, `still_red`, and `newly_green`. A newly red file
contains the initial error and the rerun outcome. A second failure is
`confirmed`, a pass is `flaky`, and a missing or unsuccessful rerun is
`unconfirmed`. The entry records the first red SHA, the last observed green SHA,
and the first-parent merge commits after the green SHA through the red SHA.
An unknown green SHA or unavailable merge history is recorded as null. Runs
recorded before comparison support and `not run` suites have a null comparison.
Add `log=confirmation` to the runner API request to read the rerun log when available.

`fleet runner log [--sha <sha> | --run <id>]` prints the full log. `fleet runner errors [--sha <sha>]`
prints every red file with its full first error. Both default to the last recorded
run and take `--repo`.

The roadmap page shows a full-suite health chip in its header for a project once it has a
run, a running reservation or a tripped breaker. It reads two optional fields of
`/api/runner?repo=…&state=1`: `tickets`, the numbers of the open auto-filed
tickets, and `breaker`, `{"reason": "..."}` while tripped. Tracking does not send
`breaker` yet.

### Automatic Bugs

After each completed run, the loop files every confirmed or flaky newly red file
as a Bug labelled `auto-filed`, through the same validation and creation path as
`fleet ticket`. Fleet creates the label and checks that the issue carries it.
Files share one Bug only when their first error is identical.
`[full_suite]` `milestone` names the open milestone for these tickets and the
optional `parent` names their parent issue, such as `"#12"`. A body that fails
validation, including one with no milestone, files nothing and is logged.

Only a normalized path of a file at the tested commit is filed. Paths with
control characters, backticks, commas, angle brackets or backslashes are logged
and skipped. Error text is never published. The Bug and its
comments carry the recognized error types, the tracked module the error points at
and a fingerprint, and the `fleet runner log --run <id>` command that reads the
run log through `FLEET_API_URL` and `FLEET_API_TOKEN`. The Bug names the suspect merges, runs on the `normal` tier and stops
when the file is green on a later run. A flaky Bug records both outcomes. Each
file has a `Runner key:` line made from its path and original error.

The project database records each Bug before it is created, and that record is
the only proof that Fleet owns an issue. A labelled issue found on GitHub is
never adopted. An open Bug in the record with the same key gets a comment instead
of a second ticket. A create with a lost reply is recovered through its own
record's marker, whether
the issue is open or closed. If it was closed before that read, the loop logs the
decision and files no second Bug for that run; a later newly red run files as for
any closed Bug. If the label was removed before that read, it stays removed and
the Bug is replaced like any unlabelled Bug. Each create has its own
identity in that marker and in its branch name. An issue whose label is not yet
confirmed is left out of `tickets`. A label removed from a Bug is not restored, and stray admission
leaves an auto-filed issue alone until its record is complete.

A filed Bug lists every file with its rerun outcome and suspect merges in full.
When the merge list does not fit GitHub's size limit, the body names the last
green SHA, the first red SHA, the merge count and the `git log` command that
lists them all.
A body over GitHub's size limit is refused and logged. The milestone title is
used exactly as configured.

Each later run adds one comment to the open Bug of a still red file, and
`fixed at <sha>` to the open Bug of a newly green file. The loop never closes a
Bug. Pending filing work is kept when old runs are trimmed. Failed GitHub writes
are retried, and later runs of the same files wait for them. A retry finds an
issue or comment whose reply was lost, and confirms that a Bug is still open and
labelled before using it. A run with pending work or an open Bug filed from it
keeps its record and log. `/api/runner?repo=…&state=1` lists the
open auto-filed issue numbers in `tickets`.

### Circuit breaker

Before filing, Fleet checks each completed run. It stops filing when the suite
or confirmation could not run, the number of newly red files exceeds
`[full_suite].newly_red_limit` (default 10), or results at the same SHA disagree
outside the requested confirmation files. A failure that passes on its own
confirmation rerun is still eligible for a flaky Bug. Only admitted runs
advance the comparison baseline and last-green SHAs. A suppressed failure can
still qualify for filing in a later run.

`[full_suite].daily_ticket_cap` defaults to 20 tickets per project per UTC day.
Fleet skips the whole run if the cap is already reached or it cannot reserve one
new ticket per eligible cause. Reservations cover a retry or a previous Bug
closing during filing. They carry over at midnight until the cause is settled.
Each issue POST charges the UTC day at the time of the write. A create with an
uncertain reply keeps its charge for that day and is checked for an existing Bug
before retrying.

A run rejected at admission writes no Bug or comment. Fleet lists one `full suite breaker` item on the Needs a decision list (`/api/decisions`) with the reason, run ID and SHA of the newest trip and a count of older ones, and wakes no session. The item leaves once a later run is admitted.

When the newest `[full_suite].not_run_escalation` runs (default 2) are all `not run`, Fleet publishes one `full suite not run` item on the Needs a decision list (`/api/decisions`) with the first and latest SHAs, the reason, both log paths and the latest log's last lines. Another `not run` with the same reason adds nothing; a different reason replaces the item. A pass or fail removes the item and restarts the count. Fleet reads each recorded verdict once, in order, and keeps the count and reason across run pruning. The item stays on the list without being sent as mail.
`/api/runner?repo=…&state=1` exposes the latest trip as `breaker: {reason}`. A
healthy run clears the breaker. A daily-cap trip also clears at UTC midnight.

## Issues filed outside Fleet

The loop checks open issues without a Project card against the same ticket lines
as `fleet ticket`. When the named milestone is open, it sets the milestone and
blockers before adding a Todo card. An issue labeled `later` gets a card and
remains on hold. A refusal is logged once per issue per UTC day.
