# Changelog

## Unreleased

- The roadmap page shows Active, Roadmap, Milestones and Outcomes one after another in a single scroll, with no top-level tabs. Needs attention sits at the top of Active, Sections links jump to each section, and a section keeps its filter or view through live updates. The Active table scrolls sideways inside its own region when it is wider than the page.
- The roadmap page drops the Next up tab and its Waiting list. A ticket shows one status led by the worker's question or the wait reason, with the full message one click away in Details. Worker questions, operator holds, dependencies and Fleet warnings are separate, a question no longer marks the stage as failed, and worker times are labelled Assigned, Last lease update and Last activity.
- Worker replacement verifies a launched worker's pane from Orca's current terminal list, where `tabId:leafId` stands in for a missing `recordedPaneKey`: exactly one row with the saved handle, pane and execution host in a complete, untruncated host scope proves it, and a conflicting key, a changed handle on the same pane, a wrong host, duplicate or malformed rows never authorize a close. Stop and absence checks treat a listed pane as live under any handle. Replacements already held as `stale or ambiguous terminal handle` are rechecked each loop and recover only through the usual ownership and exact-close checks.
- Operators can use [`fleet redirect-wait`](docs/rounds.md) to replace a resolved operator wait with a linked open blocker while preserving the saved gate, evidence and retry counts.
- The loop settles an uncertain replacement only when Orca reports its worker terminal stale and a strict terminal list on a reachable host shows no row for its pane or dispatch, or when a terminal list whose host scope covers the worker's recorded execution host shows no row for its handle or pane, so a blocked ticket resumes and closed tickets drop out of `/api/loop` `uncertain_replacements`; a live or unprovable terminal stays uncertain, and a refused close still retries its stop.
- `fleet skip-ci <n> --reason <text>` lets the operator start one head's review without green task CI; the reason is posted on the issue once, and landing CI still runs.
- A full-suite breaker trip wakes the registered orchestrator terminal instead of a tab titled `orchestrator`; with none registered the wake fails visibly and the trip stays pending. Two consecutive `not run` results (`[full_suite].not_run_escalation`) send one red-run alert and publish one Needs a decision item with both SHAs, the reason, the log paths and the log's last lines; a new reason alerts again and a pass or fail clears it. Full-suite loop log lines keep the verdict, the error class and known Fleet reasons such as `the command could not run (exit 2)`; any other message is omitted.
- `fleet ticket` reads `Tier:` and `Kind:` strictly and refuses, before any write, a value that is not exactly a configured tier or `backend`/`ui`, a variant or indented label, or a duplicate, naming the line. The loop holds such tickets, and pre-tier lines such as `backend, hard`, as `unknown tier` instead of mapping them to a tier.
- `release_workflow` in `fleet.toml` can list several workflow files; red runs of those workflows on pull requests into the staging or production branch wake the orchestrator once per pull request and attempt.
- Each project lands one ticket at a time through a landing slot, so a green landing run is no longer discarded because another ticket merged first.
- `fleet decisions settle` keeps a parked wait off Needs a decision until its wait text changes, its round moves, or seven days pass.
- A lease the loop releases, or an In Progress card with no lease or round, puts its card back to Todo with no agent route, and `fleet release` clears a launched route too.
- `fleet settle-round <n> --reason <text>` lets the orchestrator end a closed ticket's round after inspecting a PR that merged on a different head or base, and runs its post-merge cleanup.
- A metadata landing round accepts `fleet done --pushed` for a tree-change head that descends from the failed head, so a test-only fix gets fresh task CI and review without a release.
- Only Grok's launch prompt opens with `/goal`; every other agent's brief starts with its plain goal line.
- Fleet reads Orca's account usage at every seat choice and loop check; the 5-minute checker, `fleet accounts check`, the Refresh button and `/api/accounts/check` are gone.
- The loop restarts a live coder whose account is at its limit on a free account, before it starts new tickets.
- When `fleet handoff` or `fleet restart` stops the incumbent and the successor does not start, the error says so, the coder's exit is recorded at once and the loop is asked to restart the ticket. If the start is unconfirmed, the error says a retry joins it.
- The loop recognises Codex's folder-trust screen as a startup prompt, so it holds the account and moves the ticket. A Claude or Codex coder with no first turn after `FLEET_FIRST_TURN_SECONDS` (default 600) on any other screen raises one `no first turn` decision with the account and the last lines of its screen.

## 0.1.0

- Added the seven Fleet parts and the `fleet status` and `fleet --version` commands.
- Added PR checks for lint, command behavior and architecture rules.
