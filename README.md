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
