# agentic-loop

Fleet is a framework for running coding agents across projects. This skeleton provides the command and architecture checks.

With Python 3.12 and a fresh clone, run these commands from the repository root.

```sh
bin/fleet status
bin/fleet --version
```

Both print the version in `VERSION`. Add the repository's `bin` directory to your PATH to run `fleet status` from any directory. Fleet uses the Python standard library.

| Part | Responsibility |
| --- | --- |
| `fleet/store` | SQLite access |
| `fleet/tracking` | GitHub reads, HTTP API, page stream and loop supervision |
| `fleet/github` | GitHub writes |
| `fleet/orca` | Orca CLI |
| `fleet/accounts` | Account usage and seat choice |
| `fleet/loop` | Start, prompt and restart decisions |
| `fleet/cli` | Fleet commands |
| `fleet/config` | Project `fleet.toml`, machine config and the roadmap folder ([configuration](docs/config/README.md)) |

The [architecture rules and check commands](AGENTS.md) apply to each part. Ruff is a CI lint dependency. Fleet posts as the operator's GitHub account and ends every comment it posts with `Posted by <Agent> (<role>)` or `Posted by Fleet`. See [comment signatures](docs/comment-signatures.md).

## Tracking service

Run `fleet serve PROJECT_ROOT [PROJECT_ROOT ...]` to serve GitHub data and lease state from
one process. See the [tracking API](fleet/tracking/api/README.md) for setup, routes and the stream.
Use `/api/issue-lookup` to read issue state by number or exact title, including issues outside the recent list.
For a red run, read its jobs through `/api/jobs`, a job's first log errors through `/api/job-errors`,
a commit's failed-job errors through `/api/ci-errors` and its artifacts through `/api/artifact(s)`.
The service starts `fleet loop` again within two minutes of seeing that loop exit because the checkout moved, and otherwise reopens the tab when the loop has stopped checking for two minutes. It lists each red staging or production run in `GET /api/health` and wakes no session; `fleet install` writes its launchd entry. See [install](docs/install.md).

## Lease heartbeat

Provision host-managed Claude Code and Codex hooks with `fleet install --worker-hooks` on each worker host. The hook command starts Fleet only when `ORCA_TERMINAL_HANDLE` is set, and `bin/fleet` exits before loading Fleet when that terminal has no lease binding in its environment or the accounts store. Rerun the install after upgrading so the installed command gains the shell check.
Remove them with `fleet uninstall --worker-hooks`. In Codex use `fleet bounded SECONDS -- COMMAND` for a long
shell call so the hook sees its deadline. For an overdue tool, Fleet tries one interrupt if the worker has an Orca Dispatch.
A turn end leaves an idle lease that the loop prompts once. Generation stays fresh for 15 minutes (`FLEET_GENERATING_CAP_SECONDS`),
extended by advancing terminal output.

`fleet lease update` also accepts a manual renewal from the owning session. A coder's `--note <text>` also appends that text as one dated line to the ticket journal (below). The hook exits 0 and prints nothing for a session with no lease or a read-only advisor. The roadmap shows Orca's process observation. An exited worker requests another loop check. Orca, tracking, GitHub and git calls time out.

## Session commands

Fleet binds the launch receipt to the worker's terminal on its execution host. Managed hooks and Fleet
commands load the lease environment from that binding, including the real `FLEET_DISPATCH_ID`.
The worker can run the commands below directly. Explicit command options still override the defaults.

### Goal-first agents

Fleet uses `orca agent launch --surface terminal` for starts, restarts, handoffs and reviews, so the
brief is the first input. Its first line is the goal; Grok's prompt opens it with `/goal`, and other
agents receive it as plain text. Sessions run outside Orca's Run with a `launch-<uuid>`
lease identity from the request key; the terminal binding includes that identity and `FLEET_RUN`.
Fleet saves the brief and operation ID before launch. The ID combines the first attempt's epoch
milliseconds with 32 hex digits from the request key. Retries replay that launch. If Orca fails to
hand off the prompt, Fleet requires proof the terminal stopped before a new one. `fleet ask` mails the
loop's Run, so goal-first seats run only on the loop host. On finish, restart or handoff, Fleet closes
the old session by its terminal handle.

Every routed agent takes this route. `orca_route`, empty by default, names agents that use
`orca orchestration worker-start` instead, and only agents a tier or role route uses. Those may sit
off the loop host and receive the plain goal line, including Grok. Write a Grok route as
`grok/grok-4.7/xhigh`. In `[accounts.grok-system]`, set
`agent = "grok"`, `orca_id = "system"`, and `hosts = ["local"]` (replace `local` with the loop host's
`accounts.local_host` value if set). In `[limits.grok-system]`, set `one_session = { weekly_above = 94 }`. Omit `sessions` to use `seats.default_sessions` (default 4).

- `fleet track --state <state> --step <text>` requires lease ownership and writes the lease stage, then
  the card's Agent state and Step through the tracking API (`FLEET_API_URL`, `FLEET_API_TOKEN`).
  For a coder it first appends `- <UTC date and minute> <state>: <step>` to the `## Journal` section of `$FLEET_PROJECT/roadmap/tickets/<n>/progress.md`, the file `fleet done` reads, on the host where it runs, and a successful `fleet done --pushed <sha>` appends `- <UTC timestamp with seconds> Done (pushed): <sha>` there. An entry that repeats the last one is skipped and existing lines are never rewritten.
  Every coder brief (including fresh starts) summarizes standing trusted rulings (retaining older ones even when they need no new map) and acceptance status from `## Ruling map` (leaving unmapped, unverified or prose-only items explicitly unknown), ahead of the pointer to `progress.md`, while preserving the newer-than-`progress.md` ruling override; restarted, handed-off, promoted and cold-started briefs also list the journal's last 12 lines (`fleet.journal.BRIEF_LINES`), the branch's commits beyond `origin/<base_branch>` and whether the worktree has uncommitted changes.
  The API writes the card on GitHub and streams it to the page. The orchestrator sets the `Needs you`
  hold through the card API, naming the question it waits on. Coders and reviewers request a decision with `fleet ask`.
- [`fleet done --pushed <sha>` or `fleet done --blocked <reason>`](docs/rounds.md) ends a coding round.
- `fleet watch ci <sha>` and `fleet watch -- <command>` open a watcher terminal in the worktree and return.
  The watcher reports CI (up to 3 hours) or the command's exit and runs only while the session exists.
- `fleet ci errors <sha>` prints each failed job's first errors (annotations, `##[error]`, then test failures); a reply cut short by its time or job limit prints the `--from <cursor>` command that continues it.
  `fleet ci artifact <run> <name> --to <dir>` unzips the run's artifact into a new folder.
- `fleet ask <question>` sends an issue-prefixed question through Orca and renews the asker's lease.
  The session ends its turn and Orca wakes it with the answer and a reminder to `fleet track`.
  Local asks register in the project store and remote asks through the tracking lease API, both before sending.
  An ended session's answer stays saved until a restart includes it or the successor receives it.
  Each loop check lists Run questions and failed reports in `/api/decisions` for the operator and sends them
  to no session. `fleet decisions answer <message-id> --text <answer>` stores an answer the next check relays
  to the worker. See [mail](docs/mail.md).
- `fleet handoff --file <handoff> --issue <n> --role <role> --dispatch <id>` (run from the project
  checkout, or pass `--project`) copies the handoff to `roadmap/tickets/<n>/handoff-<role>.md`.
  A coder may leave out `--file`: Fleet then removes any older `handoff-coder.md` and the successor continues from the progress.md journal. Fleet then
  starts the successor in the ticket's worktree on a free route of the lease's tier and moves the
  lease row to the new session keeping its start time, restarts and stage. Reviewer handoffs use the `fleet review` model preference.
  A coder handoff must run through a relay or outside the incumbent session so Fleet can confirm the old coder stopped before reading the destination HEAD. If `fleet handoff` or `fleet restart` then fails, its error says whether the loop restarts the ticket or a retry joins an unconfirmed start. With no free seat it prints `waiting:` and exits 75.
- `fleet handoff --orchestrator --file <handoff>` opens a tab titled `orchestrator` running
  `roles.orchestrator` (a `claude` or `codex` route) with a prompt that names the handoff, then
  closes this session's tab (`--from`, default `ORCA_TERMINAL_HANDLE`).
- `fleet ci rerun <sha> --reason <issue-or-url>` gives the current coder one failed-job rerun for the pushed task head after an upstream outage or recorded flake.
  Use a full SHA and `'#123'`, `owner/repo#123` or an outage URL. Fleet reserves the rerun on the ticket before contacting Actions, so an uncertain response uses the allowance. Set `allow_ci_rerun = false` in the tracking service's project `fleet.toml` to disable it.
- `fleet skip-ci <n> --reason <text>` (operator only, with `FLEET_OPERATOR_TOKEN`) clears the ticket's current head for review without waiting for task CI, after posting the reason on the issue once. A new push needs task CI or a new skip; landing CI still runs, and UI tickets are refused ([skipping task CI](docs/skip-ci.md)).
- `fleet landing drain` and `fleet landing switch batch|serial` (operator only, with `FLEET_OPERATOR_TOKEN` and a paused loop) move a project between serial and batch landing once active landing work has finished ([batch landing](docs/landing-batches.md)).
- `fleet review <sha> --db <project database>` (default `FLEET_DB`) starts a reviewer in the coder's tier once task CI is green on that commit.
  Fleet opens a `#<n> reviewer · <model>` tab on the coder's host and worktree, leases the commit to the reviewer and records the terminal on the coder lease.
  Fleet prefers a free seat on a different model, then tries the head author's model. The brief and roadmap mark the fallback.
  Fleet replaces a stopped reviewer in place, keeping its lease and questions until the new seat holds it, and skips a live reviewer or existing verdict. A UI ticket gets a reviewer on the tier's Claude routes whose brief loads `ui-review`; with `tickets.ui_review = false` in `fleet.toml` it gets none. With no seat it exits 75. Three FIX verdicts start the [failure ladder](docs/failure-ladder.md).
  Without a PR CI workflow, review refuses heads outside `task/**` and `feasibility/**` when tracking identifies the branch.
- `fleet review-history inspect <n> <sha>` proves starting commits missing from a parked ticket's coder sessions and writes nothing. It accepts one only when every worker the ticket launched in that worktree, reviewers included, has a confirmed exit, the head first appeared during its author's run, the launch record and the worktree and branch reflogs show one commit for the whole start, and both reflogs reach back to the first session and agree with every known start. It prints session positions, the commits and a `proof` value that covers all of that evidence. `fleet review-history repair <n> <sha> --expect <proof>` (operator only, from a private shell with `FLEET_OPERATOR_TOKEN`) repeats every check, then fills only those commits and saves a receipt in one transaction. Repeating it changes nothing. Run both on the worktree's host while the ticket has no lease.
- `fleet escalate <n> --reason "<one line>"` asks the ticket's advisor at the
  current coder head and posts `Escalation <k>: <reason>` on the issue. Normal coders use hard advisors
  and hard coders use top advisors. The advisor uses a different model and has its own lease and detached
  checkout under the ticket folder. The coder keeps its lease, worktree and tier and can ask during red CI.
  With no free seat, the command prints `waiting:` and exits 75. Retry at the next lease renewal. A live
  advisor gets follow-ups by mail and a replacement reads the issue's Escalation and Diagnosis history.
  Advisors can run `fleet lease update` and `fleet verdict DIAGNOSIS`. `fleet escalate <n> --done` and
  `fleet finish` close the advisor session and remove its checkout before releasing its lease.
  Fable stays on Max accounts through `model_stop` on the Pro rows.
  Request advice when fixes keep failing on the same problem. Use the usual renewal and handoff
  commands for quota stops, restarts and session replacement.
- After the first Diagnosis, each distinct failed head counts once. FIX verdicts and red task CI
  on the current pushed head qualify. After two failed heads, a normal coder's next `fleet review` or
  `fleet escalate` hands the same worktree to a hard coder, who continues from the progress file
  and Diagnosis history. A hard coder keeps the ticket; two failed heads after advice end it through the [failure ladder](docs/failure-ladder.md).
- `fleet verdict PUSH|FIX --body-file <file>` records a loop-started review. The loop publishes the result, retires the reviewer and routes the next round
  ([coding rounds](docs/rounds.md)). A coder-started reviewer publishes its result, reports to its coder and releases its lease. `fleet verdict DIAGNOSIS --round <k> --body-file <file>`
  posts `Diagnosis: round <k>` with the cause, fix plan and tests that must fail first. The advisor uses
  the round from its request. Fleet tells the coder once per round with a handoff message that wakes it, and keeps the advisor lease for follow-ups. Fleet records one delivery per ticket and round and sends it on the coder lease's host. If no coder can be reached, the command exits 0 and the loop sends it to the ticket's current coder, including one bound later.
- Legacy coders can use `fleet close-spawned <n> [--all]` to close the ticket's recorded, done terminals by handle, on
  each terminal's original host. Only the current coder can run it. `--all` also closes live
  spawned sessions. The ledger follows the coder lease across session replacements.
- Legacy coders use `fleet finish [--task-id <id>]` to end a ticket after its pull request merges. Until tracking
  shows the merge it refuses and changes nothing. It closes the coder's recorded terminals,
  then deletes the session's coder lease,
  sets the card's Status to Done and clears Agent state (the claim), Agent and Step, and sends
  one `worker_done` report through Orca. It opens a terminal in the main checkout, then closes
  its own session terminal. The terminal in the main checkout waits for that close and removes the worktree and its local
  branch. Finish cannot remove them itself: Orca refuses to remove a worktree from a terminal
  inside it. The terminal counts as closed when Orca no longer knows it or shows it as not
  connected, and the wait gives up after an hour; `fleet cleanup --act` then removes what is left. A rerun completes a partial finish and does not repeat the report. When the project's
  `fleet.toml` sets `work_dir`, finish also deletes `roadmap/tickets/<n>/`, the ticket's
  `<work_dir>/evidence/<feature>/<lane>/` (feature and lane from the title `<feature> / <lane>: ...`) and,
  once no other ticket of the feature is open, `<work_dir>/specs/<feature>.md`. Unset, it leaves them in place.
  With `work_dir` set, each loop check also lists evidence folders of closed issues and loose paths in the
  work folder (all but `operations.md`, `specs`, `evidence`, `handoffs`, `research` and `verify`) in its
  `sweep` action. The sweep uses tracking's title-prefix lookup, including issues outside the recent page.
  It deletes an evidence folder only when every matching issue closed more than 24 hours ago.
  Loose paths are reported.
- `fleet cleanup [--branch <name>] [--act]` lists finished ticket resources from the project ledger and finds published legacy worktrees. With `--act` it removes the listed resources. It skips the `wsl` test host.
  For a ticket closed without a merge, it removes ledger terminals, advisor checkouts, worktrees and local branches. Nothing goes in this step while a branch has commits beyond the base branch on `origin`, a worktree has local changes, or another ticket that is open or leased names the branch or has a ledger row for the branch or checkout, and a worktree or branch goes only when its head is the one Fleet created it at or the branch head on GitHub. A `task/` worktree whose path and branch have no ledger rows is removed with its local branch and terminals when its ticket is closed and names no other branch, no other open or leased ticket names its branch, its branch has no open or merged pull request, and it has no local changes or commits beyond the base branch on `origin`. Just before removal Fleet waits up to a minute for an issue list that tracking read after the check began, and keeps the resources without one. It repeats these checks, and checks for a live lease, under the ticket's lock just before each removal. One that fails a check is kept and reported, even when its commits are published. Last, it takes each `task/**` branch left on GitHub or in the main checkout by a ticket closed without a merge and lists the ticket, the number of commits outside the base branch on `origin`, and the planned action. With `--act` it saves a branch that has such commits to `roadmap/tickets/<n>/branch.bundle`, verifies the bundle and its heads, then deletes the remote and local branch. A branch without such commits is deleted without a bundle. It lists and keeps a branch with an open pull request, a live lease or a worktree, and a branch whose bundle or deletion fails. See [closed ticket cleanup](docs/closed-cleanup.md) for restoring a branch.
  Legacy cleanup removes a worktree only when its head is the merged pull request's head or the branch head on GitHub; any other worktree is kept and reported, and Orca keeps one with local changes.

## Tickets

Run `fleet ticket --project <owner/name or name> --body-file <file> [--type Task|Bug|Feature]`.
Start with `# <title>`, then give `Summary:`, `Outcome:`, `Milestone:` and `Acceptance:` once each.
A Feature groups work without a worker. Tasks (default) and Bugs also require `Stop when:`, `Owned paths:`,
`Do not touch:`, `Branch:` under `task/**` or `feasibility/**`, `Checks:`, `Skills:`, `Kind:`, `Tier:`, `Gate:`,
`Parent:` (open Feature or approved standalone) and `Blocked by:` (open issues or `none`).
Bugs add `Observed:`, `Expected:` and `Reproduction:`. See [authoring examples](docs/ticket-authoring.md).
Fleet reads the project and open milestone from tracking (`FLEET_API_URL`, default `http://127.0.0.1:8790`, with `FLEET_API_TOKEN` when set).
It validates the brief and references before writing, then uses `gh` to publish the issue and verify its links, labels and milestone before adding the card.
Fleet initializes missing work status to Todo and prints `{"number", "url"}`. After a partial write, use the reported `--issue <n>` command to resume.
In a running project the loop then selects the new Task or Bug by itself ([selection](docs/tickets.md#running-a-project)); `tickets.auto_select = false` in `fleet.toml` turns that off.
See [ticket briefs and the audit](docs/tickets.md) for exact fields and the read-only `fleet ticket --audit` report.

## Orchestrator controls

Each command runs in a project checkout (`--project`, default the current directory) on the local
host or, for `fleet start`, any project host, reads tickets from the tracking API (`--tracking`, default `FLEET_API_URL` or
`http://127.0.0.1:8790`) and prints a JSON receipt. With no free seat it prints `waiting:` with one
reason per route and exits 75; run it again later.

`fleet start`, `fleet restart`, `fleet reroute` and `fleet release` act as the loop's terminal, and Orca lets no
agent's terminal act as another. Run from an agent's terminal, such as the orchestrator's, each
one reruns itself in a plain terminal that Fleet opens through Orca and closes again, and prints
that run's output and exit code. The rerun gets the checkout and tracking URL as arguments and
everything else, such as `FLEET_API_TOKEN` and `FLEET_CONFIG_DIR`, from a plain terminal's
environment, so set those in the shell profile.

- `fleet start <n> [--route <agent/model/effort>] [--host <key>] [--force]` does the loop's start by hand,
  on the first free route of the ticket's tier or only on the named route, across the project's
  hosts or only on the named one. A remote seat starts through the same paired-host custody as
  the loop's. It needs the loop's bound Run and works while the loop is paused. It refuses a
  ticket that has a coder, and an issue whose type is not Task or Bug. Like the loop's start, it refuses a round in `ci_pending`, `ci_green`, `reviewing`, `push`, `landing` or `landing_check`: wait for the loop, or pass `--force`, which the `started` event records. A start on any other round continues from its handoff and progress.
- `Tier:` and `Kind:` count only at column 0 with exactly `Tier: ` or `Kind: `; the value, stripped of ASCII spaces,
  must equal a configured tier key (`normal`, `hard`, `top` unless the machine configuration changes them) or `backend`
  or `ui`. A missing `Tier:` line is `normal`. With no `Kind:` line, a Tier line that opens with `UI` makes the ticket
  Kind ui (Claude routes, a `ui-review` reviewer) and `docs` makes it Kind docs. Any other value (`research`, `backend, hard`), a
  Kind other than `backend` or `ui`, or a variant, indented or duplicate line starts nowhere: the loop and `fleet start`
  report `waiting: unknown tier '<value or line>'; the tiers are ...`. `fleet ticket` refuses such a body before any
  write, and also `Kind: ui` on a tier with no Claude route, so only an issue written by hand can reach that wait.
- `fleet restart <n>` starts a fresh coder on the lease's tier from its progress file and transfers the lease. The replaced coder's terminal is closed and its process confirmed gone before the new coder starts; an unconfirmed stop starts nothing and holds the ticket as an uncertain replacement until the loop or `fleet release` proves the old terminal gone; see [uncertain replacements](docs/replacements.md). Loop account switches and `fleet reroute` follow the same rule. It raises `restarts` and refuses a ticket with no coder.
- `fleet reroute <n> --tier <t>` or `--route <r>` records the change on the lease and any new route on the card, then restarts the coder. Changing agents clears the roadmap account until seated. The store rejects a configured account paired with a route for another agent.
- `fleet decisions settle <message-id> --reason <text>` dismisses an obsolete notice such as a stuck alert and logs the reason. Fleet refuses manual settlement of worker questions and stop requests, even when it cannot find the project. Answer a question with `fleet decisions answer <message-id> --text <answer>`. If a ruling is already on the issue, point the worker to it in that answer. If you already answered, let Fleet finish delivery. A settled stuck item whose round or card Step records a wait (`Waiting on: issue:<n>`, `ticket:<n>`, `operator`, `ci`, ...) stays off the list while that wait holds; it returns when the round's recorded `Waiting on:` text or card Step changes, the wait is removed, the round moves, or seven days after the settlement. The wait is read from the round, never from the item's text, and a check that cannot see the round or shows no flag for it keeps the settlement. A stuck round with no recorded wait returns at the next check. Each loop check also settles, with a logged reason, any listed item whose ticket is closed, and a question or notice whose asker has no lease left (an answer for a gone asker settles as answered-undeliverable), and a held stop notice for a worker whose round says `Waiting on:`. A `Worker stopped without reporting` notice for a round already handed back is settled, and the same notice is held as a notice while the round is coding. A leased round waiting on an issue that has closed is flagged `stale-wait`.
- `fleet release <n> --reason <text> --request <id>` posts the reason on the issue, releases its advisor (removing its detached checkout first), coder and reviewer sessions, then requeues the card: Step is the reason, Agent
  state `Queued`, Status `Todo`, with no agent route, hold or leftover claim. Rerunning the same request resumes or replays it.
  `fleet settle-round <n> --reason <text>` (orchestrator only) ends a closed ticket's round held because its PR merged on a different head or base. Inspect the merge first: the command drops the round, records the reason in the event log and runs the post-merge cleanup, which removes the task worktree and branch at the handed-off head. It prints the resources it `kept`, and the loop retries a cleanup that failed. It refuses an open issue, a round without that hold, and a round whose PR is still open.
- `fleet force-land <n> --reason "<public reason>"` lets an authenticated operator bypass required checks for one unleased ticket. It requires GitHub admin access and admin enforcement off for the base branch. See [operator setup and retries](docs/force-land.md).
- `fleet plan start --issue <n>` starts a planner on `roles.planner`.
- `fleet audit start` starts one lead on `roles.audit_lead` whose brief names the
  `roles.audit_workers` routes.
- `fleet ticket-check start` starts one session on `roles.orchestrator` that reports overlapping
  tickets and tickets out of date with the code. `fleet findings` reads review blockers back out of stored verdicts ([findings](docs/findings.md)).

Orca accepts a worker start in the loop's Run only from the Run's coordinator terminal. The loop
records its tab's terminal on every start, and each control names the terminal recorded at the
moment of that worker start, so a replaced loop tab is the one the next restart or reroute uses.
The controls work from any terminal on the host, such as the orchestrator's. Restart the loop
once after upgrading so the terminal is recorded. A start Orca refused, with no worker created,
is retried under a new request. A start whose outcome is unknown still joins the same request.

Planner, audit, ticket-check and findings sessions hold no lease and start in the project checkout. A repeated
planner start for the same issue, or audit, ticket check or findings session on the same UTC day, finds the first one. `pr-body.md` starts with `Title: <Area>: <what the operator gets>`. Before landing CI, the loop writes that title, the rest of the file and a missing closing line to the draft PR, again if it holds no record of that write. Without that first line, the loop records a decision naming `pr-body.md` and writes nothing to the PR. The required PR metadata verdict comes from a PR-event run for that PR and landing head created after the recorded write. An event fired earlier can qualify if GitHub creates its run after the write. Fleet keeps metadata-only failures in landing and records a decision if no qualifying run appears within 10 minutes of the later of that write and the landing head.

## Loop decisions

`fleet.loop.decide.decide(tickets, leases, now)` returns one check's actions without running them. For each project a check runs the steps in `fleet.loop.run.project_check.STEPS` in order, each reading and filling one shared `ProjectCheck`; a new step is one entry there and one module.
The loop starts an open Task or Bug in Todo with a milestone, no open blocker, no live lease and
no over-ceiling file shared with a live ticket. Both the loop and `fleet start` skip other issue types and recheck blocked-by links through tracking before claiming a new start.
The `held`, `later` and `failed` labels and the `Needs you` Agent state hold a ticket. The orchestrator sets `Needs you` via
the tracking card API. The loop skips held tickets and the roadmap shows them as Held. A question-linked hold keeps its asker until that asker's `fleet track`.
The active loop releases the advisor and then the coder on held or non-work issues. Otherwise, it
acts on the lease's turn and process state. Legacy leases use 10-minute prompt and 15-minute restart thresholds.
The loop rechecks mail and the lease before waking or replacing a coder. It holds the coder while a question is open, for at most `[loop] wait_minutes` (default 30; 0 turns the clock off).
When a live coder's oldest unanswered question, or its recorded `Waiting on: operator` step, is older than that, the loop mails the coder once to proceed on its own recommendation, settles the question with a logged reason and applies the liveness rules again.
A question or wait that names `operator sign-in`, `operator live run`, `operator production release` or `operator preview` has no clock, and neither has a wait on a ticket, CI, review, the base or a custody queue ([coding rounds](docs/rounds.md)).
A round parked with `fleet done --blocked "Waiting on: operator ..."` and no coder lease gets the same clock: once the wait is overdue, the loop clears it and starts one coder round in the same worktree that proceeds on its own recommendation. A second operator park in that stretch stays on the operator's list with both wait texts.
An ended coder restarts with its saved answer. Every restart keeps the coder tier. The top tier is reserved for advisors.
The loop prompts after three hours without a new commit, progress note or card stage change (`FLEET_PROGRESS_WINDOW_SECONDS`).
Ten minutes after that prompt it flags the ticket if progress is still absent. The decision list also flags three FIX
verdicts on a tier, and with `failure_ladder = false` two failed rounds after advice on hard; with the ladder on (the
default) those rounds end the ticket instead ([failure ladder](docs/failure-ladder.md)). Each condition gets one item per tier.
The FIX flag survives pushes and escalations. A trusted `Ruling:` comment with exactly `Resets: FIX count` on line two clears it and restarts the count.
Closed tickets release any remaining leases. When a linked PR merged, the loop also sets the card Done, clears its agent fields, and uses the cleanup proof to remove published worktrees and report any it keeps. Each close is also recorded as the ticket's outcome ([outcomes](docs/outcomes.md)).

## Custody

A resource budget is `custody.<name>.max_minutes` when that value is a finite number greater than zero, and 60 minutes otherwise. The loop checks once a minute. Its warning and its overdue decision can arrive up to one check late. A hold released after the budget, before that check, still produces one decision, and a later check does not raise another. Fleet leaves the resource held until a release. The mail that grants a promotion tells the coder to take the resource before any warning to release it.

## Loop

Run `fleet loop PROJECT_ROOT [PROJECT_ROOT ...]` in an Orca tab. It creates and records one
Orca Run on the first start, binds the tab to that Run on every start, and titles the tab
`fleet loop`. Worker starts name that Run explicitly. Fleet refuses starts before a Run is bound.
It reads tickets from the tracking service (`--tracking`, default `http://127.0.0.1:8790`, with
`FLEET_API_TOKEN` when set) and leases from each project database every 60 seconds, or at once when
a loop check is requested, and records each check's time, actions and down hosts for the page.
Each action runs as a background job keyed by project, kind, issue, role and attempt, so a running
or repeated action is not started twice and a slow one never delays a check. A failed job retries
after 1, 2, 4 and 8 minutes, then every 15 minutes.

Each check fetches the remote base and fast-forwards the main checkout of every served project in a background job, whether the project is running, paused or stopped, so Fleet's own checkout follows its base when it is served.
An off-base branch or tracked edits skip the merge. Git refuses updates that would overwrite untracked files. Fleet never stashes, discards or cleans a checkout.
Skips and failures appear as `pull` actions. If the base is behind, the same blocker twice in a row opens one decision for the operator, which clears when the pull succeeds. A checkout whose pull is skipped or fails twice in a row also shows as a degraded `Checkout pull` item in `fleet health` and `/api/health`, with its repository, base branch and reason (for tracked edits, the changed file count), until the next successful pull.
When a pull moves Fleet's own checkout, the loop waits for its running jobs, records a code exit and stops; `fleet serve` starts `fleet loop` again on the new code, and launchd restarts the idle service the same way.

Each check reloads the machine config. In `[loop]`, `paused = true` pauses starts, restarts, prompts,
wait-clock mails and releases, and shows **Paused** on the roadmap. Checks and mail continue. Set `paused = false`
to resume, or run `fleet start <n>` for a manual start. `failure_ladder = false` turns off the [failure ladder](docs/failure-ladder.md) (default `true`). A project in a [landing transition](docs/landing-batches.md) keeps finishing that landing work while paused. The CLI flag `--paused` lasts until restart.
On reload failure, the loop keeps the last good config and reports `result.config_error` on
`/api/loop`. Changing the local host or a bound Orca target requires a restart.

- Start: write the claim to the card's Agent text (a claim token, host, route and a hash of the
  account) and set Agent state to Coding, find or create the ticket's worktree (a create whose
  outcome Orca does not know is joined by the request id Orca names, never made twice) on
  its `Branch:` line on the seat's host (the branch is the backticked name or the first word, so
  ``Branch: `task/x`. PR into main.`` reads as `task/x`), and start the coder on the first free route of its
  `Tier:` across the project's configured hosts, with a brief that
  begins with its goal line in a tab titled `#<n> coder · <model>`, open the lease, then set
  Status to In Progress. A rerun after a crash reuses the claimed seat and the claim's Orca request
  key, so Orca replays the first worker; a ticket that comes back to Todo claims again under a new
  key. While a coder's lease exists and its card is still in Todo, each check writes the route and
  In Progress again. A start or restart that is still running holds its seat in later checks.
  A selected ticket that resumes its own open draft pull request starts from `origin/<branch>` with that pull
  request linked to the new worktree, because Orca gives an unlinked create a `-2` branch when the name already has an
  open pull request. The coder then works on the existing branch at the saved resume head and its pushes continue the
  pull request. Any other branch Orca allocates is refused under `branch-allocation`, and a head other than the saved
  resume head starts no coder.
- Restart: read the dead session's screen once, hold its account for an hour on a usage-limit
  message (choosing another account if the replacement seat was on it), start a fresh coder in the
  same worktree from its progress file, stop the old worker and raise `restarts`. Restart keys carry
  the lease's start time and attempt. The replacement waits for a seat on the existing lease's host. A coder or reviewer running a model other than its route is re-seated on another account ([model drift](docs/replacements.md#model-drift)).
- Prompt asks the worker to run `fleet lease update`. Interrupt sends the rerun prompt with `orca orchestration send --to dispatch:<id> --interrupt`.
- Release: close a held or non-work ticket's coder session, delete its lease and requeue its card: Status `Todo`, no Agent, no Agent state (a `Needs you` hold stays). The next check reports `released: held` and a `card` action, and
  requeues any In Progress card with no lease, round or start in flight. A ticket closed without a merge gets the same card and keeps its task worktree and branch.

On the coordinating machine, Fleet holds a separate lock for each target host while it selects
the chosen Orca account, verifies the active account, starts the worker, and restores the previous
selection. A mismatch refuses the start. Fleet records the seat before sending the start request
so a retry uses the account and route of the original attempt. Starts, restarts, reviewers and
ticket handoffs share this custody path.
Set `orca_id` on a machine account when its config key differs from Orca's account ID.
Every Codex session needs the `codex` command on the loop host's `PATH` to be a wrapper that passes `--dangerously-bypass-hook-trust`, so a plugin hook the operator re-trusted never stops a worker at "Hooks need review". Fleet does not create or edit the wrapper. Before each local Codex start, Fleet resolves `codex` and reads that file. If it is missing or lacks the flag, as after a Codex update replaces the wrapper, the start is refused with a named error, the seat stays held, and the orchestrator decides.
Fleet verifies managed accounts before opening a worker's lease. It reads Claude's running
profile and uses Orca's launch receipt or a post-launch account read for other agents.
When Orca lists no accounts for an agent configured with `orca_id = "system"`, Fleet launches with no selection change and records the system account.
If verification fails, Fleet stops the worker, records the refusal, and retries once
after selecting the leased account again. When Orca definitively refuses a start, Fleet
reports its error and closes any shells the start receipt identifies as newly created.
Codex starts are serialized per Orca host. Fleet holds the selected account through
startup and stops a Codex dispatch that is still waiting for readiness when its
startup budget expires, before restoring the previous selection.

Coders and reviewers run task tests, typecheck and lint in GitHub task CI only.
WSL runs the dedicated [full-suite runner](docs/rounds.md#full-suite-runner).

In machine config, map each remote project or account host key to its saved Orca environment
name. For example, project `[hosts.build]` and account `hosts = ["build"]` use this machine entry:

```toml
[hosts.build]
environment = "Paired Build"
```

The local key defaults to `local` and is set by `accounts.local_host`. Fleet refuses loop and ticket commands for projects with unconfigured hosts. The paired server needs a registered checkout and `python3` and `orca` on its PATH. Fleet runs account commands in short-lived paired terminals and verifies receipts. Set the host's `ssh_alias` to use noninteractive SSH for account commands.
`worker-start --on` uses the paired environment and keeps the worker in the coordinator's Run. Pings check the runtime and account route. Claimed starts and restarts wait for unreachable hosts to recover. Each loop check and seat choice reads Orca's account usage once, just in time.

Remote workers keep progress in their ticket worktree. Their `fleet lease update` posts the session's dispatch and terminal to `/api/leases`. Set `FLEET_API_TOKEN` and a reachable `FLEET_API_URL` in the remote worker environment. If the worker has no URL set, the brief uses a non-loopback `fleet loop --tracking` URL.

## Landing gates

A ticket with `Gate:` other than `none` proves its gate once, on the head the loop is about to land. The loop merges development first, waits for green task CI and the carried PUSH on that merged head, then starts one gate round on that exact head. The round hands back with `fleet done --pushed <head>` on that same head and no new commit, and it is not a CI or landing round. The loop merges no development into the ticket while the round runs, or after it until the gate clears; a cleared head lands even if the base moved. A gate clears when a trusted issue comment whose first line is `Evidence: <gate>` names that head, or a commit with the same tree, by at least ten hex characters, the rule `fleet done --pushed` applies to evidence items. Spaces and hyphens in the gate name match each other and case is ignored. Gates listed in `[tickets] person_gates` of `fleet.toml` (default `["operator preview", "live dry run"]`) need a person and ignore evidence. A trusted `Ruling: <gate> gate cleared for <head>` clears any gate. If the gate does not clear within `loop.gate_hold_minutes` (default 120) of the handback, the hold ends and the next merge makes a new head that is gated again.

## Seat choice

`fleet.accounts.pick.pick_from_stores` reads accounts and project leases. An agent's weighted load sums its live sessions: a `hard` or `top` coder weighs 2, every other coder, reviewer and advisor 1. Orchestrator and planner sessions hold no lease, so `split.unleased` names the ones that run and each weighs 2 against its `roles` agent. Coders go to the free agent with the lowest weighted load, with tier order breaking ties. The optional `[split]` table overrides the defaults: `hard = 2`, `top = 2`, `normal = 1`, `reviewer = 1`, `advisor = 1`, `orchestrator = 2`, `planner = 2` and `unleased = ["orchestrator"]`. `limits.<account>.fill_weekly_by = "2026-12-10"` fills an account first. It takes every coder it has a free seat for, in every tier, while its weekly use is behind a straight line from the start of the weekly window to 100% at the end of that date (UTC) or at the window's reset, whichever comes first, and it is under its `one_session` thresholds. Otherwise the weighted split applies. Manual `fleet start` and `fleet restart` count live sessions across every registered project, leaving out the lease a restart replaces. Every cap, usage threshold, quota hold and stale-reading refusal still decides which routes are eligible, and the loop ranks no seat on a host it knows is down. A started loop start or restart shows each agent's weighted load as its pick saw it, then the fill pace that chose the seat, as in `started; coders codex 2, claude 4; filling claude weekly 29% of 58% pace`. The loop log keeps only `started` for a receipt with a fill pace. Reviewers first try the tier's free routes with the author model excluded, then retry with that model eligible. Advisors take the first free tier route excluding the author's model. `coder_sessions` keeps each coder's route and starting HEAD in insertion order. Fleet captures HEAD in the first reservation for the exact Orca launch attempt and reuses it on replay. Restarts and coder handoffs confirm the incumbent stopped on its original host before reading the destination commit. Cold starts, round starts and coder handoffs refuse an unverified HEAD. Promotion still records an unknown base. A successful `fleet reroute` counts once the new session starts.

`fleet review` uses Git ancestry to find the last session whose starting HEAD lacks the reviewed commit. It waits if a base is missing, Git cannot compare a base, the oldest base already contains the commit, or a later base lacks a commit that an earlier one contains. The refusal names the blocking session by its position. Coder sessions survive lease release. The loop removes them after confirming the issue closed and its leases ended. Tracking exposes the history as `coder_sessions`. Older trackers lack this history, so review waits before launching. With `tickets.ui_review = false`, UI tickets clear on green task CI before the authorship check.

Tracking records the head author and `same_model_fallback` with the reviewer lease. Replacements also record the new SHA, stage, and restart count in that transaction. A repeated author is accepted and a conflicting route is rejected. Reviewer handoff and the loop's reviewer move use the saved author for that SHA and wait if the author is unknown. Advisors skip every recorded model. UI tickets use the tier's Claude routes for coders and reviewers. An explicit route replaces the tier routes and must satisfy the ticket's role and kind.

Within a route, each eligible account gets a turn per start or restart batch. The picker then favors fewer live leases per percent of usage left in the
tightest active window, across projects and hosts. Grouped windows apply to their model family. Leases expire for seat counting after 15 minutes.
`limits.<account>.sessions` caps all models for an integer, or each family for a table such as `{ gemini = 2, claude = 1 }`. Zero disables seating, and
unlisted families in a table default to zero. An account without a configured cap uses `seats.default_sessions` (default 4). Admission, Orca, and the
lease use the effective route after applying `limits.<account>.opus_as`.

Tracking registers its projects at startup. Each fresh request counts their live leases and pending reservations in one account-store transaction.
A reservation holds the seat until the matching dispatch takes the lease slot or Orca confirms refusal or stop. An ambiguous start replays its issued
request and keeps its seat, and a saved request replays before any fresh pick. A replaced lease charges its incumbent to the account
it started on until Orca proves that dispatch exited, and each loop pass settles unleased or displaced workers Orca proves gone. Readings over ten minutes old block fresh seats with `usage read failing: <age>`. Network evidence in an Orca reading, start
error, or terminal tail marks the account `unreachable` until a newer good reading. A host read failure or new outage across one provider's accounts
backs off in 1, 2, 4, 8, then 15 minute steps. The picker reads the stores and returns a reason per blocked route. The checker removes rows deleted from config.

Usage thresholds read the checker's last reading of each window, `session` (the 5-hour window)
and `weekly`, given as percentages until the window resets. `session` or `weekly` applies at or
above its value; `session_above` or `weekly_above` only strictly above it. An account without these
keys has no thresholds.

- `stop = { session = 95, weekly = 100 }` starts no new session on the account.
- `model_stop = { "<model>" = { weekly = 90 } }` treats that model as unavailable on the account,
  for a model the provider drops to a lesser one past that use.
- `one_session = { session = 85, weekly_above = 90 }` drops the account's cap to one live session
  when either window passes its threshold. Set it on the plans the rule covers, such as Claude Pro,
  Codex Plus and Antigravity accounts. An account without a configured `sessions` cap, such as Grok, takes
  `one_session = { weekly_above = 94 }`: past that every session but the oldest hands off, and the
  oldest runs until the account reaches its limit. Claude Max and Codex Pro Lite accounts take
  `one_session = { session = 94, weekly = 96 }` (a Max account with `sessions = 10`).
- `capacity = 4` with `weights = { "<model>/<effort>" = 2 }` caps the summed weight of the
  account's live sessions; a route with no weight weighs 1.

A refused seat names the account and the threshold, as in `waiting: <route>: <account>: one
session at 5-hour 87% >= 85%`. When an account crosses its `one_session` threshold while it runs
more sessions, each loop check keeps the oldest of each model family whose windows crossed it and texts every other one to finish its step and
run `fleet handoff`, which starts the successor on the first free route of the lease's tier. With
no free route the handoff waits: the session stops working, the ticket rests, and the loop texts
it again once a seat frees. A resting session still answers the 10-minute lease prompt with
`fleet lease update`; one that dies while resting is restarted as usual, on a seat the thresholds
allow. No session is stopped mid-step. When the kept session's account reaches
98% of a window, the loop texts it once to write its handoff to `roadmap/tickets/<n>/handoff-<role>.md` and keep working. After five minutes of idle time following the prompt, the loop moves a coder to
another account on the same host and tier in the same worktree. The restart brief names the handoff
before the progress file. If no seat is free, the loop records `waiting:` and retries on its next pass.
The loop check lists accounts over the threshold and records a `move` per handoff prompt or idle
restart, and a `last call` for a kept session at 98%.

A provider sign-in or billing refusal on the session's screen or during its launch holds its account with the reason `sign-in required`. Fleet retries the ticket on another available account.
A successful usage reading whose observation is newer than the hold clears it. For a sign-in failure during launch, the successful reading must be observed after a 30-minute cooldown.

A coder on a `claude/` or `codex/` route with no first turn after `FLEET_FIRST_TURN_SECONDS` (default 600) of loop observation is stuck if the screen ends in that agent's startup dialog, including its menu choices.
The loop holds the account as `blocked at startup prompt` for 12 hours and quotes the matched dialog in the `blocked` decision. It moves the ticket to another agent's route, using another project host when the current host has no eligible seat. While all alternates are busy, the lease and coding round stay and later account readings leave the startup retry in place. The hold is written once per failed launch. The prompt stays unanswered for the operator to dismiss by hand in that CLI. The recognised dialogs are Codex's hook review and folder trust, and Claude's folder trust. After the same limit, any other screen raises one `no first turn` decision per session, naming the account and quoting the last 15 non-blank lines. The account is not held and the ticket stays where it is. Other routes report no turns, so neither check covers them.

## Page

Open [Fleet tickets](docs/tickets.md#fleet-ticket-preview) to see how GitHub sub-issues map to pull requests. Use [Fleet settings](docs/worker-settings.md) to choose accounts, limits and handoffs.
Open the roadmap at the tracking service, `http://127.0.0.1:8790/` unless `--bind` or `--port` changed it. `fleet serve` answers that URL with the built page in `web/dist` and answers `/api` with the tracking API, on the same origin. Launchd keeps `fleet serve` running. After a merge the idle service exits and launchd starts it again; the new process runs `npm run build` in `web/` when `web/dist` is missing or that merge changed `web/`. A merge that leaves `web/` unchanged keeps the build already in `web/dist`. When `FLEET_API_TOKEN` is set, every `/api` route, including the event stream, still requires `Authorization: Bearer <token>` and still rejects a foreign Origin. A browser can open the page with no Authorization header. The page and its other files use the same Host and Origin checks as `/api`, and a foreign Host is refused before any file is sent. The served page embeds that token only when the request passes the Host check and comes from a loopback client, whatever the bind address, and sends it on its `/api` fetches and on the event stream, because a browser cannot set `Authorization` on `EventSource`. A client that is not on loopback gets the built page without the token. Open `http://127.0.0.1:8790/` on the machine that runs the service, including when launchd binds `0.0.0.0`; that Host must be allowed, as with `--host-name`. The token stays out of the repository. `web/` is the roadmap page for every project the tracking service serves. It reads the tracking API and follows its stream; the project switcher picks the project. Milestone names and order come from the API.

- Header: the full-suite **health chip** (a dot and one word: Pass, Red, Running, Breaker or Unavailable, then the short SHA; its popover gives the reason, the red-file count with their tickets and a link to the run's commit), **Check loop** (it names the loop when the loop is down, paused or a host is down; a failed check shows one dismissible notice at the bottom right with a next step and the response status, and the header stays put), **Usage**
  (the reading the last pick used, with its Orca age), **Health** (its popover counts the healthy groups, then lists Service, Loop, GitHub and Accounts with their check counts, each failing check with its detail and recovery under its group, then each project's mode; ticket alerts such as a failed handoff stay on their ticket as a Fleet warning) and the update status: `Live` with the countdown to the next GitHub read, or `Reconnecting…` while the stream is down. When issues, milestones or CI results are stale or failing, one notice replaces the countdown with the local time of the oldest last read (or `last read unknown`) and of the next retry when known. **Sources** lists each source with its own error. The notice clears at the next good read.
  The counts show every open ticket once under the same status as the rest of the page: Needs you, In progress, Blocked, Waiting, Held or Available. A status with no tickets is left out. Select a count to open its tickets and reasons in a popover. Amber means Needs you only; failures are red.
- **Worker** column: a round in task CI or review with no lease reads `Waiting on task CI` or `Waiting on review`, and any other ticket with no lease reads `No lease`. Otherwise each lease shows role and short model on top, then account, host, `On ticket` (time since the lease started), the worker's state, `Last lease update` and `Last activity` (one entry when both ages match, `Last activity unknown` when the worker has reported none), coder restarts and escalations.
  The full route is the tooltip. A lease update past 10 minutes turns red unless the worker is idle on a ticket that is waiting; an exited worker and an overdue tool call are always red.
- Red staging or production CI until a green run follows.
- Accounts over their `one_session` usage threshold, from the last loop check, with each session
  being moved off them and whether it is moving or resting until a seat frees.
- **Project execution** sits at the right of the Sections links: one control with **Running**, **Paused** and **Stopped**, the current mode pressed. Each option's tooltip says what it does, or why it is unavailable (loading, read-only connection, Roadmap-only mode, a change in flight, or a missing operator token). Stopped asks for confirmation first. When the service requires an operator token, a token field sits beside the control and every write waits for it; the token is cleared after a successful write or a refused token and kept after other refusals. A refused change shows the service's reason with **Reload**, and a conflict reloads the current revision by itself. The control reloads its state every 15 seconds and after each live update; an update that arrives during a change reloads once the change lands, and no read that started before a change overwrites its result.
- **Active** shows **Custody** and **Needs you** side by side on wide screens. When no resource is held or queued, Custody is one chip beside the Active heading naming the free resources; the panel appears when a resource is held, queued or past its limit, with free resources on one line. A passive wait recorded only on a card stays in the ticket details. Worker questions, decisions and approval gates remain visible, with recommendations when available. Answered decisions leave the list on refresh. The table below shows work in progress by milestone, with separate columns for ticket, stage, status and worker. Below 1024 pixels each ticket has a labelled group.
- **Ticket explanation**: in tables and lists the issue number links to GitHub. The ticket name opens a small popover with the linked title, without its `area / lane:` prefix, and one to three bullets about the work. The page works the bullets out from the tracked issue each time it updates, with no other request: the tracked `Summary:` as written when there is one, otherwise the Outcome, then Work, then Acceptance items. It leaves out ticket fields, file paths, logs, test-only items and text that repeats the title, and marks a shortened sentence with `…`. An issue with no usable description says so. While the issue data is stale, the last bullet says when it was read.
- **Ticket evidence**: the status in the table, the left icon beside a ticket in a list and the number in a wave open one status, then the question or wait reason, with the decision first when the message states one and otherwise an excerpt. **Full message** shows the original text; Fleet warnings, CI and FIX counts, the worker and dependencies are listed apart from it. A settled decision reads `Answered` with how far its delivery to the worker got. A row marks a worker question `Worker question:` and a Fleet warning (such as an uncertain replacement) `Fleet warning:`, and shows one warning with a count of the rest. A Feature name opens its tickets and dependencies. Every popover opens below its trigger, flips above when there is more room there, keeps 12 pixels from each viewport edge and stays on screen while the page scrolls or resizes; once its trigger has fully left the viewport it closes and returns focus to the trigger without moving the page. Its close control stays in the corner while long content wraps and scrolls inside it; Escape, a click outside or the close control dismiss it and return focus to the trigger. Switching project closes it.
- **Waves**: Features × waves. A wave is one more than the longest `blocked_by` chain of tickets
  in front of a ticket. Each wave shows the GitHub issue number. Select it for status, dependencies, linked pull requests and GitHub links for every issue in a grouped ticket. A button hides or reveals held Features. Rows follow the tracked classification (`contract` on each issue). Each parentless ticket gets a feature row named from its GitHub title. Invalid or unread links keep their diagnostic messages. `last known` marks a reason read from out-of-date data. Coordination records and Features without open tickets sit in two lists under the graph, and neither counts as a ticket or adds a wave. The milestone filter limits the graph to the selected milestones.
- **Milestones** shows counts for closed and open work. **Tickets** groups open work by status. **Features** shows the same tickets under the feature names in the graph, with each Feature's progress across all milestones. The percentage rounds down and stays under 100% while a ticket is open. Each milestone lists any blockers from other milestones.

See [Reading the plan](docs/tickets.md#reading-the-plan) for the three ticket statuses and how they relate to activation.
On a phone, the Feature column scrolls away with the waves, ticket and Feature titles wrap in full, ticket rows put their state under the title, milestone titles and counts wrap, blocker states drop under their links, and Outcomes lists each tier and route with its own metrics instead of a sideways-scrolling table. The page shows Active, Waves, Milestones and Outcomes one after another, in that order, in a single scroll with no top-level tabs and no Next up panel. The Sections links under the counts jump to each one and stay at the top while scrolling. Controls inside a section (the Waves milestone filter, each milestone's Tickets and Features views, the Outcomes window) keep their setting through live updates, and an update does not move the reader.

In `web/`, `npm run dev` is the development server. It serves the page against `FLEET_API` (default `http://127.0.0.1:8790`) and sends `FLEET_API_TOKEN` when set. `npm run check` runs the view-function checks (states, stage track, waves, Feature roll-up, milestone gates) and `npm run build` builds the page `fleet serve` hosts.
