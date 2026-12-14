# Changelog

## Unreleased

- `fleet ticket` refuses a `Tier:` that is not a configured tier and a `Kind:` other than `backend` or `ui`, naming the value; the loop holds pre-tier lines such as `backend, hard` as `unknown tier` instead of mapping them to a tier.
- `fleet settle-round <n> --reason <text>` lets the orchestrator end a closed ticket's round after inspecting a PR that merged on a different head or base, and runs its post-merge cleanup.
- A metadata landing round accepts `fleet done --pushed` for a tree-change head that descends from the failed head, so a test-only fix gets fresh task CI and review without a release.
- Only Grok's launch prompt opens with `/goal`; every other agent's brief starts with its plain goal line.
- Fleet reads Orca's account usage at every seat choice and loop check; the 5-minute checker, `fleet accounts check`, the Refresh button and `/api/accounts/check` are gone.
- The loop restarts a live coder whose account is at its limit on a free account, before it starts new tickets.

## 0.1.0

- Added the seven Fleet parts and the `fleet status` and `fleet --version` commands.
- Added PR checks for lint, command behavior and architecture rules.
