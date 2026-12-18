# Tracking HTTP API

Run `fleet serve PROJECT_ROOT [PROJECT_ROOT ...]`. Each root needs a `fleet.toml` and an
ignored `roadmap/` directory. The service uses `roadmap/project.sqlite3` for that project's
leases and the machine's `accounts.sqlite3` for account readings (the last one a pick took), loop check requests and
results. Set `GH_TOKEN` or `GITHUB_TOKEN` with read access to the configured repositories
and Projects boards and write access to their card fields.

After a poll cycle in which issues, issue details and comments all succeeded, at most every 30 seconds, the
service writes those three answers with their fetch times to `roadmap/tracking-snapshot.json`, which the
required `roadmap/` ignore keeps out of git. The file holds no credentials, cursors or card revisions and is
replaced atomically with a schema version; a failed or partial cycle leaves the last file in place. On start,
serve checks the whole file against one schema and installs it only as an answer cache: the poller starts cold,
and until it has good data for a source, reads of that source answer from the cache with the original fetch
time and `restored: true`, so `age_seconds` and `stale` stay true. Ordinary issue and lease reads then need no
GitHub calls; `&fresh=1` and the loop's freshness rules are unchanged. An issue read that includes cached
comments reports the older fetch time and is stale when either part is; issue and list reads that use restored
details or comments report their fetch time and `restored: true`. Once the poll confirms a source, its cached
answer is dropped for good. A missing, unreadable, other-version or
schema-violating file, or one whose details do not match its issue list, logs one `tracking snapshot … unusable` line and starts cold with nothing restored.

The default address is `127.0.0.1:8790`. Use `--bind` and `--port` to change it.
A non-loopback bind requires `FLEET_API_TOKEN`. When that variable is set, send
`Authorization: Bearer <token>` on every route, including the stream. Use an encrypted
private network for remote hosts. This is a service-wide credential for trusted fleet
clients. If clients use an alternate hostname, pass `--host-name` to allow it.

## Read routes

Use the configured `owner/repository` string as the `repo` query parameter.

The issue list and its live updates include the [proposed Fleet ticket](../../../docs/tickets.md#fleet-ticket-preview) once per group.
The lowest numbered open member carries `fleet_ticket`. Its `issues` array lists the members, and `feature`, `milestone` and
`batch_label` identify the grouping. The proposal includes status, blockers, reasons, linked PRs, branch, commits and PR text.
Standalone work has a null `feature` and one member. Organizing issues carry a separate `tracking_ticket` value of
`feature`, `parent` or `coordination` and have no execution selection. Single-issue lookups omit the plan because they lack the complete set of siblings.

A matching closed dependency can set `resolved_wait` on list and numbered reads. Its `closed` field names the dependency.
A nonempty `remaining` keeps the work held. The original GitHub `card` stays intact.

| GET route | Response |
| --- | --- |
| `/api/projects` | Configured repositories, board numbers, workflow names and branch names |
| `/api/issues?repo=…` | Issue sample with bodies, issue `type`, card, GitHub issue links, leases, linked pull request and `round` (the stored `state`, `ci_rounds`, `fix_rounds` and `blocked`, `asking` for an unanswered question, `hold` as `operator`, `question` or `null`, `waits_on` as the `repository` and `number` of each issue the loop reads the reason as waiting on, and `needs_person` for a reason whose wait itself is a person (`Waiting on: operator`, `orchestrator`, `approval`, `ruling`, `permission` or `please decide …` directly after the colon); a person word elsewhere in the reason, such as `Waiting on: issue:2554. Ruling: …`, is not one; the whole field is `null` with no round row), `batch` (for an issue labelled `later`, the batch ticket number the newest trusted `Ruling:` comment or else the body names as `batch #<n>`, `batch (#<n>)`, `batched into #<n>` or `batch ticket #<n>`; otherwise `null`; list rows only, read from cached comments), `contract` (the [ticket audit](../../../docs/tickets.md#reading-the-report) of the row, also on numbered reads, made from samples tracking already holds), and `waiting` (unanswered `questions` of live leases as `id` and `text`, and `question_hold` for a question-linked hold; `null` with neither). See [Issue attention](#issue-attention) for the current decision state |
| `/api/issues?repo=…&number=…` | One issue with up to 1,000 comments. Ordinary reads use the poll for up to 30 seconds when the issue has matching details. Confirmed card writes overlay the poll until it catches up. An unresolved invalidation still forces a live read. Identical misses share one live read while it runs against the same issue-list snapshot and pending card revision. Ordinary poll hits include cached comments from the repository feed. A missing or stale feed falls back to conditional REST reads. With `&fresh=1`, concurrent reads share issue details and reuse them for less than three seconds within the same poll observation and card revision. The loop sends `X-Fleet-Caller: loop` to accept a poll only when both the issue list and that issue’s board details are under three seconds old. Each fresh request independently revalidates comments so callers see their own writes |
| `/api/issues?repo=…&number=…&comments=1` | Fresh comment sample only. Verdict stops use this after repeated detail timeouts to check publication and conflicting reviews. |
| `/api/issue-lookup?repo=…&number=…` | Issue number, title, state and closure timestamp |
| `/api/issue-lookup?repo=…&title=…` | Same fields for an exact, case-sensitive title |
| `/api/issue-lookup?repo=…&prefix=…` | An array with those fields for every title starting with the prefix |
| `/api/milestones?repo=…` | Milestone sample keyed by number |
| `/api/pulls?repo=…` | Pull request sample keyed by number |
| `/api/runs?repo=…` | Workflow run sample keyed by ID |
| `/api/runs?repo=…&sha=…` | Runs for a full commit SHA, keyed by ID. See [poller caching](../poller/README.md). `&fresh=1` reads GitHub again instead of reusing a cached sample |
| `/api/workflow?repo=…&name=…` | For a workflow file name: its `state` and `path`, the repository's `default_branch` and the file's `text` on that branch, or `null` when the file is missing. Read live on each request |
| `/api/jobs?repo=…&number=…` | Job list sample for the run ID's current attempt, with each job's status, conclusion and ID |
| `/api/job-errors?repo=…&number=…` | Job log sample with up to 40 matching lines in log order, with ANSI escapes removed; `incomplete` names a log cut at 64 MiB or stopped early. Pass the job ID. |
| `/api/ci-errors?repo=…&sha=…&cursor=…` | Every failed job of the commit's completed runs, ordered by run and job ID, with its first error lines (failure annotations, then `##[error]` lines, then test failures and other matching lines, each without repeats), at most 20 lines of 300 characters for each of 10 jobs. A short SHA resolves to the full one, whose runs are read on demand. One deadline of about 35 seconds bounds every lock wait, page and log read, and a log read stops at 64 MiB. A reply that stopped early names each reason in `incomplete` and gives `next`, an opaque cursor of run, attempt and job IDs to pass as `cursor`; unread runs stay in it and a rerun's new attempt is read again. `next` is null when every failed job was read. The reply also gives `pending` runs, and each job's `error` names an unread or cut source |
| `/api/artifacts?repo=…&number=…&name=…` | Artifact sample for the run ID, optionally only that name: `artifacts`, each with ID, name, size and `expired`, read within 8 seconds |
| `/api/artifact?repo=…&number=…` | The artifact's zip (`application/zip`, at most 512 MiB, read within 100 seconds) for the artifact ID; 404 for an unknown or expired one and 504 when the read runs out of time |
| `/api/heads?repo=…` | Branch head sample keyed by branch name |
| `/api/runner?repo=…&state=1` | Runner reservation, last recorded SHA and, when any exist, open auto-filed issue numbers in `tickets` |
| `/api/runner?repo=…&sha=…&run=…&log=1` | `runs`, the recorded [full-suite runs](../../../docs/rounds.md#full-suite-runner), newest first, optionally only those of a SHA prefix, or the one named by `run=<run id>`. With `log=1`, the newest match as `run` and its `log` text or `null` |
| `/api/leases?repo=…` | Lease rows with session (dispatch, terminal, host, account, route, tier), stage, age and restart count. Optionally filter by `number` |
| `/api/status` | GitHub REST and GraphQL budgets, including each budget's `points_last_hour_by_source` for rolling-hour spend by read source. `rest.issue_reads_last_hour` counts live numbered issue requests by caller (`by_caller`) and repository-qualified issue (`by_issue`). A shared read counts once for the initiating caller. Conditional responses and failed requests count, cache hits and comment requests do not. Also includes next poll time by project, source ages, staleness, errors and the last attempt’s `duration_seconds` for each polled source, and `code` (`started`, `head`, `stale`) with `stale_code: true` when the checkout moved past the commit serve started from. A managed restart includes a `restart` receipt with its target commit, outcome and any startup error |
| `/api/loop` | Loop check request and latest result, plus `code` and `stale_code` for the commit the loop started from. A launchd-started serve that is stale and idle exits so launchd restarts it |
| `/api/accounts` | The last usage reading a pick took: per-account windows, Orca `observed_at`, Fleet's verdict and `last_checked_at` |
| `/api/events` | Server-sent change events |
| `/api/events?repo=…&since=…&limit=…` | The project's session events after the `since` ID, oldest first, at most `limit` (default 100, at most 1,000). With `limit` alone, the newest events, still oldest first |

Poll samples contain `data`, `last_good_at`, `age_seconds`, `stale` and `error`, plus `restored: true` while a source still holds the restart snapshot.
The GraphQL budget in `/api/status` reports `demand_points_last_hour` by source, caller and reason.
For example, `card_field.loop.retry` counts points spent checking fields on retried loop writes.
`issue_on_demand` distinguishes ordinary misses before the first successful live issue poll
(`cold_restart`) from later misses (`poll_miss`), explicit reads (`fresh_read`), and card lookups
(`card_write` or `retry`). The initiating caller gets the full charge for a shared request.
Loop card jobs and transport replays mark retries. Unmarked card clients appear as `card`.
The counters restart with tracking and cover field lookups, including no-ops, but exclude mutations.

Card lookups and field checks wait if reserving the request would take GraphQL below the floor.
Fresh decisions can still use that allowance. A GitHub rate refusal during a card operation
returns HTTP 429 with the reset time when supplied. Loop card jobs share the cooldown across projects.
Budget refusals return HTTP 503 with `error`, `budget` and `retry_at` (Unix seconds).
The HTTP reason also names the budget and retry time for CLI callers. A fresh scheduled
sample remains available until stale. The retry time accounts for paid calls leaving
the rolling hour, GitHub resets and shared cooldowns. When only in-flight reservations
block a read, retry in one second.
After a GitHub jobs API server error, the jobs route retries with smaller pages and then
uses the commit's latest Actions check runs for that workflow run if the retry fails.
The fallback supplies job IDs and conclusions, with empty step lists. Successful log
samples are cached by job ID in memory, up to 128 per repository, and age from the initial
fetch. Use these authenticated routes to read CI errors within the shared REST budget.

The issue list covers all open records and up to 100 recently updated records. A numbered
read can retrieve an issue outside the list. A linked open pull request takes precedence
when several are linked. Each issue carries GitHub's `type` object (`{"name": "Task"}`), or `null`
for an untyped issue; the loop starts only Task and Bug issues. Timestamps use Unix seconds.

Numbered issue requests have four seconds for handler admission and live reads together.
HTTP 504 names the wait in the response reason and JSON error. A stalled shared fetch releases
all callers and the next request can start a replacement. A late result cannot populate the
shared cache. The repository comments feed becomes visible as soon as it completes, even
while other sources are still polling. Fresh reads still revalidate comments independently.

Issue lookup includes issues beyond the recent list. A numbered miss reads the issue
directly. Title and prefix lookups share a cache populated from the repository's
issue pages. Lookup entries are reused for up to 30 seconds. Missing numbers and
titles return 404, duplicate exact titles return 409, and a failed or rate-limited
read returns 503. `closed_at` is GitHub's ISO 8601 closure timestamp or null.

### Issue attention

Issue lists, numbered reads and issue stream updates include `attention`. Read its
`state` for the current reason and keep the other fields visible alongside it.

| State | Meaning |
| --- | --- |
| `operator` | An open linked question, operator hold on a ticket that is not deferred, explicit person wait or protected approval needs a decision. A pending landing gate appears only after proof handback, regardless of its name. |
| `orchestrator` | Fleet has an ordinary worker question or a wait for the orchestrator. See `waiting.questions` for the messages. |
| `waiting` | An open dependency blocks the ticket. |
| `answered` | The answer or settlement matches the current wait. Delivery may still need work. |
| `unknown` | Tracking cannot confirm the wait, question owner or dependency. |
| `stale` | A source is stale, restored or unavailable. Treat the displayed evidence as provisional. |
| `none` | No attention is due, including for closed issues and merged pull requests. |

- `decisions` contains `id` and `text` for each operator request. Scope IDs to the repository and issue.
  Linked requests use the message ID. Text can be null. Independent approvals remain visible with blockers.
- `blockers` lists open dependencies by `repository` and `number` from GitHub links or
  recorded waits confirmed by tracked issue snapshots. A missing snapshot cannot prove closure.
- `delivery` is null without a delivery signal. A reply can await relay (`relay`), be saved
  for delivery (`saved`), or have a worker wake in progress (`pending`, `claimed`, `sent`).
  A failed wake returns to `pending`. A sent wake does not confirm that work resumed.

An answer stays tied to the current step when the worker starts its next turn. A reply
delivered during active work on a recorded step leaves an inactive receipt and schedules
no prompt. Recording a new step ends that match even when the wording repeats. A linked
question keeps its own identity across step changes.

A deferred ticket asks for no decision. Tracking treats a ticket as deferred only when its Status is
Held, it carries the `held` or `later` label, its recorded hold is a settled operator hold, and it has
no lease, stored round, open question or approval gate. Its operator hold then adds nothing to
`decisions`, and `state` is `none`, or `waiting`, `unknown` or `stale` when a dependency or source
says so. Step text is not read as a request: ask through a linked question or an approval gate, which
stay visible on a Held ticket. Removing the label or the Held status brings the hold's decision back.
The stored hold, card and scheduling do not change.

A backstop settlement matches the same round, dispatch, reason and step within the loop's
settlement window. The display leaves the original card, labels, round and scheduling inputs intact.

## Write routes

Send a JSON object with content type `application/json`. Errors have an `error` message.
Malformed inputs return 400, unknown projects or issues return 404, and lease ownership
or force-check conflicts return 409.

| POST route | Body and response |
| --- | --- |
| `/api/cards?repo=…&number=…` | `{"field":"stage","value":"Coding"}` sets a field and returns the updated card. Fields are `status`, `stage`, `step`, `agent` and `area`. Use `null` to clear a field. A `Needs you` stage write may add `question` (a confirmed message ID or its forwarded ID, not an `ask:` receipt) to link the hold to that open question. Each hold write is an operation; ownership changes only when GitHub confirms it, and earlier unconfirmed operations then end. A write that fails before any change reaches GitHub is dropped; one whose outcome is unknown stays unsettled until the same write is repeated, which works even after the question is answered. Until then the confirmed owner stays in effect; with no confirmed owner, an unsettled question link still protects its asker. A `Needs you` write without `question` is an operator hold. Deleting a lease cancels its unsettled links. A stage or step write may add `owner` (`role`, `dispatch`, `terminal`): it returns 409 while the card shows an operator hold, a hold write is unsettled, or the linked question is open or not that session's; the link is retired only after that same session's stage and then step land. `fleet release` adds `release` (its operation ID); the reply is `{"claimed": true}`, with nothing written, once a claim other than the one recorded at the release's start, or a lease other than its original sessions, appears. Release clears that recorded claim before it sets Status `Todo`. |
| `/api/ci-skips?repo=…&number=…` | Operator only: send `X-Fleet-Operator-Token` (403 otherwise) and `{"reason": "…"}`. For an open non-UI ticket whose round waits on task CI, posts `Task CI skipped for review on <sha>` with the reason on the issue, unless a trusted comment already has that exact heading and a reason, then records the skip for that head. Requests for one ticket run one at a time. Returns `issue`, `sha`, `posted`, the `comment` URL and the published `reason`; a repeat posts nothing and keeps the published reason, even when it sends another one. A UI ticket or a round not waiting on task CI returns 409. |
| `/api/leases?repo=…&number=…` | A lease action, documented below. Returns the affected lease or `null` after deletion. |
| `/api/loop/check` | `{}` requests a check. Returns 202 with a durable `request_id`, `pending` and latest `result`. A repeat while pending returns the same request. |
| `/api/loop/result` | `checked_at`, `next_check_at`, `actions` (objects) and `hosts_down` (strings), plus `request_id` for a forced check. Returns the updated request and result. |
| `/api/runner?repo=…` | The loop sends a `reserve` object with `id`, `sha`, `started_at` and `deadline`. It uploads red evidence as base64 `data` with the run `id` and a one-based `page`, then records the run with `pages` (or inline `red`), its identity, `duration`, `outcome`, `reason` and `log`. Requests are at most 900,000 bytes. A repeated completion returns the same `recorded` ID. |

The loop can consume pending requests from the read routes, the stream
or the shared account store. A result acknowledges only the request it carries.

Lease requests take `action` and `role` (`coder`, `reviewer` or `advisor`). The `open` action
takes `stage`, optional `commit`, and a `session` object with `dispatch`, `terminal`,
`host`, `account`, `route` and `tier`. Other actions take the current `dispatch` and
`terminal`. Use `update` for heartbeat, `prompted` to mark a prompt, `stage` to update
stage and optional commit, `replace` with a new `session`, `restart` with the
`previously` observed restart count, and `delete` to remove the row. Only the heartbeat
advances the update timestamp on an existing lease.
Use `ask` with a `question` ID starting `ask:` to register a remote asker's wait before its mail
is sent, in one step with the lease check (409 if the session no longer holds it or the ID is someone
else's); it returns `{"question": …, "open": true|null}`, where `null` means a wake is in progress and
the asker retries. `asked` with the same `question` and `sent` (the sent message ID, or `null` when
nothing was sent; never an `ask:` ID) renames or drops that pending wait, and returns 409 unless the same issue, role,
dispatch and terminal asked it.
Reviewer and advisor `open` and `replace` requests can give the owning coder's `dispatch`
and `terminal` in `spawned_by` to record the worker on the coder's spawned-terminal ledger.
`open`, `replace`, `promote` and `delete` take an optional `log` object with `kind` and `text`
(at most 200 printable characters). The service records that session event in the same transaction
as the lease change, so a refused change records none.

## Session events

Each project database keeps its own log of session events, written with its lease changes, and gives
every event an increasing `id` within that project. The service deletes events older than 7 days. An event has `id`, `at`, `repository`, `issue`, `role`, `kind`,
`route`, `account`, `dispatch` and `text`; the session fields name the session that started, or the
one whose lease ended. The kinds are `started`, `ended`, `restarted`, `rerouted`, `handed_off`,
`switched_account`, `moved`, `released`, `reviewer_started`, `verdict_posted` and `worker_exited`.
Page with `since` set to the last `id` read: a page never skips or repeats an event.
A dispatch logs `worker_exited` at most once, when Orca shows its worker gone, including after its lease
ended. A requested reroute logs `rerouted` when the replacement takes its lease. A handoff that
answers the loop's request to move logs `moved` instead of `handed_off`.

## Change stream

Connect before taking initial reads. The stream starts with a `reset` event. Fetch
current state through the read routes on `reset`, including after a reconnect or a gap.
Each subsequent event has a resource name and JSON with `repository` and `data`.
The `card` event also includes `number`. Its payload is the updated card, available
immediately after GitHub confirms the write. The next successful post-write card read
supersedes the local projection. Lease and forced-check changes made through the API
also publish immediately, via `leases` and `loop_check`. Each new session event publishes an `event`
frame tagged with its `repository`, whose `data` is the event as the page route returns it. After a `reset`, page from the last
`id` read to fill the gap. Recovery from a failed initial project-log read also sends a `reset`.

The service emits changed issue lists, leases, milestones, pull requests, runs, heads,
loop and account state, and status as it observes them. Use the numbered issue route
when opening an issue or refreshing its comments. Use lease and source timestamps to
update age displays between events.

### Health reports

`GET /api/health` returns the overall Fleet status, Roadmap-only flag, per-project modes and saved selection counts,
and checks with a `group` (Service, Loop, GitHub or Accounts), status, detail and recovery instruction. `alerts` holds
ticket problems in the same shape with the group `Tickets`; they never affect the overall status. A `Checkout pull`
check in the Service group is degraded while a served checkout's fast-forward has been skipped or failed twice in a row.
`GET /api/roadmap-health` limits that report to the
dashboard process, deployed code and cached GitHub sync and budget data. Both routes use normal API authorization
and accept no parameters. Read the report status even on HTTP 200. A successful read can describe a critical failure.
