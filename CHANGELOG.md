# Changelog

## Unreleased

- A full-suite breaker trip wakes the registered orchestrator terminal instead of a tab titled `orchestrator`; with none registered the wake fails visibly and the trip stays pending. Two consecutive `not run` results (`[full_suite].not_run_escalation`) send one red-run alert and publish one Needs a decision item with both SHAs, the reason, the log paths and the log's last lines; a new reason alerts again and a pass or fail clears it. Full-suite loop log lines keep the verdict, the error class and known Fleet reasons such as `the command could not run (exit 2)`; any other message is omitted.
- Each project lands one ticket at a time through a landing slot, so a green landing run is no longer discarded because another ticket merged first.
- `fleet settle-round <n> --reason <text>` lets the orchestrator end a closed ticket's round after inspecting a PR that merged on a different head or base, and runs its post-merge cleanup.
- A metadata landing round accepts `fleet done --pushed` for a tree-change head that descends from the failed head, so a test-only fix gets fresh task CI and review without a release.
- Only Grok's launch prompt opens with `/goal`; every other agent's brief starts with its plain goal line.
- Fleet reads Orca's account usage at every seat choice and loop check; the 5-minute checker, `fleet accounts check`, the Refresh button and `/api/accounts/check` are gone.
- The loop restarts a live coder whose account is at its limit on a free account, before it starts new tickets.

## 0.1.0

- Added the seven Fleet parts and the `fleet status` and `fleet --version` commands.
- Added PR checks for lint, command behavior and architecture rules.
