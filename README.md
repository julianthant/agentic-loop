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

The [architecture rules and check commands](AGENTS.md) apply to each part. Ruff is a CI lint dependency.

## Lease heartbeat

Run `fleet lease update` from a Fleet session to refresh its lease in the project database.
The loop supplies `FLEET_DB` (the database path), `FLEET_ISSUE`, `FLEET_ROLE`, and
`FLEET_DISPATCH_ID`. Orca supplies `ORCA_TERMINAL_HANDLE`. Use `--db`, `--issue`,
or `--role` to select the database or row explicitly. The row must exist and its
dispatch and terminal must match the running session.

## Loop decisions

`fleet.loop.decide.decide(tickets, leases, now)` returns the actions for one loop check and runs
none of them. It starts a ready ticket: open, card in Todo, a milestone, no open blocker, no live
lease and no over-ceiling file shared with a live ticket. It prompts a coder whose lease is 10
minutes old, once, and restarts a coder whose lease is 15 minutes old. The third restart with no
new commit moves the ticket up a tier; at the top tier the restart is marked for a decision.
Reviewer rows and leases of closed tickets get no action. Each action's key is its issue, role and
attempt.
