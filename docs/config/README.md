# Configuration

Fleet reads two files.

- `fleet.toml` at a project root describes the project. Commit it. See [fleet.toml](fleet.toml).
- `config.toml` in `.config/agentic-loop/` under your home directory describes the machine: route
  tiers, role models, accounts and limits. Set `FLEET_CONFIG_DIR` to read another folder. Never
  commit it. See [config.toml](config.toml).

On the loop host, `fleet loop` keeps terminal log lines and a check-by-check action history in
`loop-logs/YYYY-MM-DD.log` under the machine configuration directory. Lines use UTC timestamps.
At its first write of each UTC day, the loop removes dated files more than 14 days old.
Action entries retain safe reasons such as `skipped: host down` and omit private details.
In the event feed, `by hand` marks events from the manual start, restart, reroute, release and
handoff commands.

## fleet.toml

| Key | Required | Meaning |
| --- | --- | --- |
| `repository` | yes | `owner/name` on GitHub |
| `board` | yes | GitHub Project number |
| `base_branch` | yes | branch that task PRs target |
| `task_ci_workflow` | yes | workflow that checks task branches |
| `landing_mode` | no | `"serial"` (default) or `"batch"`. Batch needs both batch keys and a prefix clear of task, base, staging and production branches. The key alone changes nothing: the operator [switches the mode](../landing-batches.md). |
| `landing_batch_prefix` | no | Branch prefix such as `landing/batch/`. Set both batch keys together or omit both. |
| `landing_batch_workflow` | no | Existing YAML filename in `.github/workflows`, such as `batch.yml`. The pair allows operator PR intake. Landing stays serial until the operator [switches the mode](../landing-batches.md). |
| `landing_batch_extra_workflows` | no | Table of other workflow files in `.github/workflows` to the path globs that require them, such as `{ "package.yml" = ["packages/**"] }`. Needs both batch keys. See [batch run](#batch-run). |
| `landing_allow_paths` | no | repository-relative files that may change in a conflict resolution while keeping a PUSH verdict (default empty) |
| `pr_ci_workflow` | no | workflow that checks `fix/*`, `chore/*` and `hotfix/*` branches; `fleet review` accepts it as well as `task_ci_workflow` |
| `release_workflow` | yes | One workflow file such as `"release.yml"` or a list such as `["staging.yml", "production.yml", "codeql.yml"]`. All names must be distinct, existing `.yml` or `.yaml` files in the project’s `.github/workflows`. An empty list fails to load. One name in either form keeps branch alerts only. With two or more names the service also [alerts on failed runs on open pull requests](../install.md) into staging or production. |
| `staging_branch` | yes | staging branch |
| `production_branch` | yes | production branch |
| `hosts.<name>.checkout` | yes, one host at least | checkout path on that host; relative paths start at the host's home |
| `custody.<name>.host` | no | a resource one coder holds at a time ([custody](../rounds.md#resource-custody)); the host must be listed in `hosts` |
| `custody.<name>.max_minutes` | no | minutes a holder may keep the resource (default 60). A finite number greater than zero, including a fraction, is that budget; any other value, including a non-finite one, uses 60. The grant, a repeated take and the grant mail show this budget, and the holder sees minutes elapsed against it. The loop mails the holder once before the budget ends. A minute check warns a hold it sees while time remains, including about a minute before a longer budget, and that warning can arrive up to one check late. It does not send that mail at or after the budget. At the budget it raises one decision that names the elapsed time and the budget, including when the holder releases before that check, and a later check does not raise it again. The resource stays held. A promotion's mail tells the coder to take the resource before any warning for that hold |
| `size_ceilings` | no | project file that lists file size ceilings |
| `tickets.always_allowed` | no | pathspecs any ticket may change without naming them in `pr-body.md` ([owned paths](../rounds.md#loop-owned-task-ci)) (default empty) |
| `tickets.auto_select` | no | `true` (default) lets a running project select each new Task or Bug with a clear contract by itself ([selection](../tickets.md#running-a-project)); `false` leaves selection to the roadmap |
| `tickets.name_in_pr_body` | no | pathspecs a ticket must name in `pr-body.md` whenever it changes them, owned or not ([owned paths](../rounds.md#loop-owned-task-ci)) (default empty) |
| `work_dir` | no | task-material folder inside the project, such as `.work`; unset turns off finish cleanup and the loop sweep |

## config.toml

Every table is optional. Each configured tier or role replaces its default below.
Write routes as `agent/model/effort`.

Set `rest_hourly_limit` in `[tracking]` to a positive integer to change the rolling REST
budget shared by all projects. It defaults to 4,000 points. Restart `fleet serve` to apply
a change. GitHub’s own limits and the polling slowdown threshold still apply.

Every routed agent starts through `orca agent launch`, so its first input is the brief's goal line,
which only Grok receives behind `/goal`. Goal-first seats run only on the loop host. The optional
`orca_route` list defaults to empty and names agents that use `orca orchestration worker-start`
instead. Name only agents that a tier or role route uses.

| Tier | Routes, in order |
| --- | --- |
| normal | Sol 6.2 medium, Sonnet 5.5 medium, Neon high |
| hard | Sol 6.2 xhigh, Opus 5.5 medium, Neon xhigh |
| top | Fable 5.2 medium, Astra 6.2 medium |

`fleet escalate <n>` uses `tiers.hard` for a normal coder and `tiers.top` for a hard coder. The advisor
uses a different model and has its own lease and detached checkout. The coder keeps its tier and
receives a `Diagnosis:` for each round. `fleet escalate <n> --done` and `fleet finish` close the advisor
and remove its checkout. The top tier is reserved for advice. Fable stays on Max accounts through
`model_stop` on the Pro rows.

| Role | Default |
| --- | --- |
| planner | Fable 5.2 medium |
| orchestrator | Opus 5.5 medium |
| audit lead | Opus 5.5 medium |
| audit workers | Grok 4.7 high, Haiku 5.5 high, Luna high; list all four in `roles.audit_workers` to add Gemini Carbon high |

### Account usage

Set `hosts.wsl.environment` to the paired Orca environment for the
[full-suite runner](../rounds.md#full-suite-runner). Fleet logs a warning and ignores
the retired `hosts.wsl.test_slots` setting when loading the config.

Fleet reads `orca account list` on every configured host at each seat choice (`fleet start`,
`restart`, `reroute`, `review`, `plan`, `handoff` and each loop check) and picks from that reading;
there is no periodic checker. The last reading is kept in `accounts.sqlite3` in the machine
configuration directory, where the Usage popover shows it. A reading older than 15 minutes, or a
failed read, makes the account unavailable as `usage stale: <age>`.

If the whole `orca account list` probe times out, Fleet records one host failure and retries
on the next check (normally within 60 seconds). A timeout leaves each account's usage and
holds intact. Fleet can seat from a reading up to 10 minutes old, the usual limit for new
starts. Repeated timeouts never extend that age. After 10 minutes, `fleet start` and the
Usage lock tooltip show `host probe timed out` with the last successful probe time in UTC,
or `never` if there was none. Network errors inside a successful response still apply to
the affected accounts.

Set `accounts.local_host` to the name used for the current host in account lists. It defaults
to `local`. Other names in each account's `hosts` list are SSH aliases. Remote reads require
noninteractive SSH and `orca` on the remote command path. Every host is read once per pass.

Each account table uses the Orca provider as its `agent` and defaults its Orca login ID to
the table key. Set `orca_id` to use a different login ID. Use `system` for usage tied to the
host's unmanaged provider login. The checker reads active and inactive managed accounts
through Orca and never changes the selected account.

When Orca reports per-model-group `buckets` for a provider (such as Antigravity's Gemini and
Claude/GPT buckets), the checker records each bucket window instead of the top-level summary
windows so exhaustion in one bucket does not hide capacity in another. When a provider's active
reading has no explicit account ID, the checker attributes it to the active or selected managed
account exposed by Orca before falling back to `system`.

A failed reading leaves the last usage windows and reset times visible, marks them stale,
and withholds that account from new work. A quota hold remains active across successful
readings until its reset time.

### Limits

Each `limits.<account>` table configures seating limits for that account key:

- `sessions`: a nonnegative integer caps total live sessions on the account across every model
  (`0` disables seating); a non-empty table of nonnegative integers keyed by model family
  (such as `{ gemini = 2, claude = 1 }`) caps live sessions per model family so one account can
  run workers from separate model families side by side (any model family not listed in the table
  defaults to `0`).
- `opus_as`: optional `model/effort` string that rewrites Claude Opus requests on that account.
- `stop`, `model_stop` and `one_session`: usage thresholds keyed `session` (the 5-hour window) or
  `weekly`, applying at or above the percentage, or `session_above` / `weekly_above`, applying
  strictly above it. `stop = { session = 95 }` starts no new session; `model_stop =
  { "<model>" = { weekly = 90 } }` treats that model as unavailable; `one_session` keeps one live
  session per model family on the account (a family's own windows decide), and the loop texts that family's others to hand off.
  Per plan: Claude Pro, Codex Plus and Antigravity `{ session = 85, weekly_above = 90 }`; Grok
  `{ weekly_above = 94 }`; Claude Max (`sessions = 10`) and Codex Pro Lite
  `{ session = 94, weekly = 96 }`.
- `capacity` with `weights = { "<model>/<effort>" = 2 }`: caps the summed weight of the account's
  live sessions; a route with no weight weighs 1.

See "Seat choice" in the root README for how the loop moves and rests sessions.

## Roadmap folder

Fleet keeps a project's tracking in `roadmap/` at the project root, with `roadmap/tickets/` inside.
It refuses to create the folder unless the root `.gitignore` ignores `roadmap/`.

## Landing status

Run `fleet landing status --project PATH` from the loop host, or pass `--db FILE` for a specific
project database. The command reads a single SQLite snapshot without creating or upgrading the store.
It prints JSON with the current stage, generation, ordered members, blockers and run. An unused slot
shows `empty` and a ticket owner shows `serial`. An interrupted operation keeps its saved stage,
operation and receipts. A slot missing its batch record shows `interrupted`.

The store reserves the same slot for a batch and records its base and ordered member heads once.
Retry the same cut with its original request ID. Updates and release require the full current
record, including revision, attempt and operation. On a stale result, read the record again
and reconcile the saved receipts before retrying. Completed generations remain available through
`store.landing_batch(generation)`.

### Batch member admission

Landing remains serial by default. In batch mode the loop first creates or adopts each task
PR, records Fleet ownership and syncs its title and body from `pr-body.md` with the issue
closing line. A first `push` round alone cannot qualify.
Batch admission also requires an explicit `Gate:` line. Use `Gate: none` when there is
no gate. Serial landing still treats an omitted line as no gate.

The batch caller uses `batch_admission.candidates` to
select owned task PRs and queued operator PRs in readiness order and passes those records unchanged to
`store.start_batch`. A candidate still needs admission under the slot before assembly.
Run `batch_admission.admit` off the loop thread with the current record for both passes.

- A `reserved` batch advances to `admitted` only after every member qualifies and its
  own auto-merge is confirmed off. A saved disarm operation requires readback before
  continuing. An uncertain write stays on hold.
- A `tested` batch with a built head advances to `merge_ready` only after the same checks
  pass again for the entire snapshot. The merger must separately verify the tested
  tree and batch checks. A moved base requires a rebuild.

Use only the returned revision. A missing result means stop and reread landing status.
Never remove a failing member from a tested tree. A task CI skip permits review of that
one head only. It supplies no admission evidence.

### Add a non-ticket PR

On the loop host, use a private operator shell with the project's separate
`FLEET_OPERATOR_TOKEN`. Both batch settings must be configured. Supply the full
reviewed SHA and repeat `--scope` for each allowed path or glob.

```sh
fleet batch add-pr 42 --project . --repo owner/repo --branch task/update-guide \
  --head "$reviewed_sha" --scope 'docs/**'
```

The open, ready PR must come from the same repository on a task CI branch
outside the batch prefix and target the configured base. Fleet checks for a
trusted author, a trusted GitHub approval on that commit, passing task CI,
required metadata, a clean merge and a nonempty diff inside the supplied scope.
A ticket claim, hold, closing reference or change requiring separate ticket
approval prevents adoption. No issue or coder is created.

Fleet disables auto-merge and confirms it before queueing the PR. Repeat the
same command after a lost reply. Fleet requires confirmation before proceeding
and will not repeat an uncertain disable on the same head. Identical requests
keep their queue position. An active batch refuses all additions and changes.

A release for a base rebuild returns eligible PRs to the queue in their original
order. Merged members and heads returned to the operator stay out of automatic
retries. Once the slot is free, rerun `fleet batch add-pr` with the current SHA
after a correction, CI rerun, review or metadata change. Fleet checks the fresh
evidence before replacing the saved entry. Use `fleet landing status` to see
queued pins and the loop log to see why selection skipped one. Queueing leaves
the project's landing mode unchanged.

An operator member has a PR number and a null issue. The batch caller passes
its pinned head and the conflict or isolated failure reason to
`batch_admission.operator_failure`. Check `fleet landing status` for the
operator hold. Keep these members out of ticket dispatch, closure and cleanup.

### Batch run

`batch_landing.advance` takes one saved step per call. The loop calls it only for a project
whose saved landing mode is batch. See [batch landing](../landing-batches.md) for the switch
and the rollback.

| Stage | Next step |
| --- | --- |
| no batch | Cut the eligible members in readiness order if the landing slot is free. |
| `reserved` | Run member admission. |
| `admitted` | Build from the pinned heads. Any [conflict](#batch-conflicts) is routed before publishing. |
| `built` | Push `<landing_batch_prefix><generation>-<request hash>`. |
| `published` | Open one draft PR into `base_branch`. Its body has no closing keywords. |
| `checking` | Save the newest run of `landing_batch_workflow`, then move to `tested` once that saved attempt succeeds. A [red run](#red-batches) splits the batch or returns its only member. |
| `returned`, `operator` | Start the next saved half. With none left, `returned` frees the slot and `operator` waits. |

#### Batch conflicts

- A ticket that conflicts with the base returns to its coder with the pinned base, member
  head and conflicting paths. After the resolution, the ticket needs green task CI on the
  new head. It needs a fresh review unless only `landing_allow_paths` changed.
- A member that conflicts with an earlier member is deferred. It keeps its round or queue
  place. Fleet leaves that head out of every cut, also after a release or restart, until the
  base contains every earlier member it conflicted with. Closing an earlier ticket or PR
  without landing it does not end the wait. A new head on the deferred member does.
- Members that share a commit are cut one at a time, so each ticket gets its own outcome.
- The remaining members move to a new generation on the same base, in the same order, and
  are admitted again. If none remain, Fleet publishes nothing and starts the next
  [saved half](#red-batches), or frees the slot.
- An operator PR that conflicts with the base moves its batch to `operator`. When other
  members are routed in the same step, that PR leaves the batch instead and
  `fleet landing status` lists it under `returned` until it is added again.

Routing, deferral and the new cut are saved together, so a restart does not repeat them.
Both generations keep the evidence under `receipts.conflicts`. A moved base, any
moved member branch or an unclear Git result holds the batch and routes nothing.
After a base move, the next step rebuilds the batch on the new base.

The cut pins the base branch and `landing_batch_workflow`. If either setting changes while a
batch is active, the batch holds with its saved PR and run until the setting is restored.
Fleet opens the PR only while the remote batch branch still points at `built_head`.

A run counts only when its repository, PR, base, branch, head, `pull_request` event and
workflow all match. Fleet never enables auto-merge.

#### Red batches

A run is red when a job of its newest attempt failed in a check step or timed out after its
checks began. Right before any split, return, operator hold, repair record or rerun, and after all
log reads, Fleet confirms the base, every member's remote head, the required checks, the saved batch
run and every failed run. It reads the checks and runs from GitHub again and compares the runs with
the latest repository poll. Anything moved, newer or unavailable holds the batch, and so does a failed
poll or a passing required check whose run started again.
A red batch run follows these rules whatever state its extra proofs are in, and Fleet dispatches no
proof for it. It also dispatches none while the saved attempt is missing, older or reads differently
after it finished, or while a new pull request run is due for PR metadata. A red extra proof alone
holds the batch.
A failed required check from another pull request workflow follows the same rules at `tested`,
even while GitHub reports the PR as blocked.

Fleet acts only when no required check is still running and every failed or cancelled one
matches a current, completed red run and its own linked job there. A passing one needs a current
passed run, or its own passed job from that run and head when another job turned that run red.
Every failed job behind a failed check needs named, completed failed steps or a proven timeout.
One gap holds the whole batch: no split, return, repair record or rerun.

- With two or more members, Fleet splits the batch into two halves in the same order. The
  left half is the larger one when the count is odd. Both halves are saved with the old generation
  and the slot passes straight to the left half. The right half waits in `pending_halves` and is
  rebuilt on the latest base once the left half has landed or returned its members. A red half
  splits again. A waiting member that no longer qualifies goes back to the queue.
- A ticket alone in a red batch returns to its landing coder with the failed jobs, their
  errors, the batch head and its own head. It counts as one CI or landing round, and a changed patch
  needs CI and review again. If the base fails the same jobs, the ticket waits on the base and
  no round is counted.
- An operator PR alone in a red batch moves to `operator`. If halves are waiting, they
  continue and `fleet landing status` lists the PR under `returned` until it is added again.
- When every failed job stopped at runner setup, checkout or a setup action, Fleet reruns
  the failed jobs once for that commit, also across generations. A lost reply uses the rerun.
  `allow_ci_rerun = false` turns this off.
- When the validation step of `PR metadata` failed and no other check did, correct the batch
  PR's title or body. The batch keeps its members and waits for a new pull request run, even if
  other jobs were proven to stop at setup. A rerun of the old run does not count.

Any other result holds the batch with its members: cancelled or stale runs, missing jobs,
and failures without a named job and check step. Rerun or resolve the run on GitHub and Fleet reads the new
attempt.

At `tested`, Fleet reads back readiness before retrying a draft and repeats member
admission. It checks the ordered parents, branch heads, required PR checks and saved run
attempt against the current generation. A new attempt returns to `checking`. A moved base
starts a new generation with the same members and no inherited results.

`landing_batch_extra_workflows` maps extra workflow files to path globs. At `checking`, Fleet
selects each workflow whose globs match the complete diff from the pinned base to the batch
head, counting both sides of a rename, every deleted path and every changed submodule
commit, whatever the repository's `diff.ignoreSubmodules` says. An unreadable or empty diff
holds the batch. Before dispatch, tracking reads the workflow and its file on the default
branch. The workflow must be active. Its top-level `on` mapping must list `workflow_dispatch` with a
`fleet_batch` string input, and its top-level `run-name` must contain the expression
`${{ inputs.fleet_batch }}` itself. Every other input must be optional or have a default, because
Fleet sends only `fleet_batch`.
Comments and other mentions do not count. Tabs, anchors, flow mappings and duplicate keys
make the file uncertain and hold the batch without reserving a dispatch:

```yaml
run-name: Package proof ${{ inputs.fleet_batch }}
on:
  workflow_dispatch:
    inputs:
      fleet_batch:
        required: true
```

Fleet saves `checks[<workflow>]` with the batch branch as `ref` and a new random `key` before
it dispatches the workflow once on that branch with `fleet_batch` set to the key. The reply's
run ID pins the `id`, and a later attempt pins the `attempt`. Fleet adopts a run only when its
`display_title` contains the saved key, so after a lost reply, a rejected request or a stop
before sending, a manual run is never taken for Fleet's. Fleet never dispatches the same
workflow twice in one generation. While any proof is saved, `checking` reads the head's runs
fresh from GitHub, so recovery and reruns do not depend on the tracking cache. No matching run, more than one run, a run Fleet did not
dispatch, a run without the key, or a red or cancelled run holds the batch. A rerun's newer
attempt replaces the pin, and at `tested` it returns the batch to `checking`. The batch
reaches `tested` only when its PR run and every selected proof are green. Before merging,
Fleet reads the commit's runs again without the tracking cache, selects again and needs an
explicit pass for exactly those proofs, each green on its pinned run, head and attempt. An
unavailable fresh read holds the batch. A manual run cannot satisfy a required PR check, and
Fleet never enables auto-merge. A rebuild on a moved base starts with no proofs and
dispatches again with a new key.

At `merging`, Fleet checks the recorded PR first. Only an exact open, unmerged PR at
the pinned head returns to `tested` for fresh checks or a rebuild. Fleet looks for a late
merge receipt before either step. Missing or contradictory evidence holds the batch.
It verifies the tested tree, both parents and ancestry on the current base before saving
`receipts.merge`. At `merged`, Fleet closes each matching PR and ticket as needed, finishes
the card and round, and retries remaining owned resources independently. Operator PRs keep
their branches. See `receipts.members` for each PR's progress. A changed head or unproved
ancestry leaves the member quarantined and the slot held for inspection. Temporary holds
and leases retry. When closed-ticket reconciliation already ended the round, Fleet verifies
the closed issue and pinned PR before completing the card and cleanup.

After a rebuild or completion, `store.landing_batch(generation)["receipts"]["cleanup"]`
records the published branch and head, plus the superseded PR number when applicable.
These resources remain on GitHub for later cleanup.

Fleet saves the push or open operation before sending it, then reads GitHub for the exact
branch head or PR. If it cannot confirm the result, the batch holds and Fleet does not send
it again. The batch continues when a later read shows the exact result. If the write never
reached GitHub, push `built_head` to the saved branch or open the PR by hand, using the values
from `fleet landing status`. A moved branch, a closed or second PR, or auto-merge turned on
also holds.
