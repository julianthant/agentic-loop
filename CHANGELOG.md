# Changelog

## Unreleased

- The loop settles an uncertain replacement only when Orca reports its worker terminal stale and a strict terminal list on a reachable host shows no row for its pane or dispatch, or when a terminal list whose host scope covers the worker's recorded execution host shows no row for its handle or pane, so a blocked ticket resumes and closed tickets drop out of `/api/loop` `uncertain_replacements`; a live or unprovable terminal stays uncertain, and a refused close still retries its stop.
- Each project lands one ticket at a time through a landing slot, so a green landing run is no longer discarded because another ticket merged first.
- `fleet settle-round <n> --reason <text>` lets the orchestrator end a closed ticket's round after inspecting a PR that merged on a different head or base, and runs its post-merge cleanup.
- A metadata landing round accepts `fleet done --pushed` for a tree-change head that descends from the failed head, so a test-only fix gets fresh task CI and review without a release.
- Only Grok's launch prompt opens with `/goal`; every other agent's brief starts with its plain goal line.
- Fleet reads Orca's account usage at every seat choice and loop check; the 5-minute checker, `fleet accounts check`, the Refresh button and `/api/accounts/check` are gone.
- The loop restarts a live coder whose account is at its limit on a free account, before it starts new tickets.

## 0.1.0

- Added the seven Fleet parts and the `fleet status` and `fleet --version` commands.
- Added PR checks for lint, command behavior and architecture rules.
