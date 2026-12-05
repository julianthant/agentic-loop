# Configuration

Fleet reads two files.

- `fleet.toml` at a project root describes the project. Commit it. See [fleet.toml](fleet.toml).
- `config.toml` in `.config/agentic-loop/` under your home directory describes the machine: route
  tiers, role models, accounts and limits. Set `FLEET_CONFIG_DIR` to read another folder. Never
  commit it. See [config.toml](config.toml).

## fleet.toml

| Key | Required | Meaning |
| --- | --- | --- |
| `repository` | yes | `owner/name` on GitHub |
| `board` | yes | GitHub Project number |
| `base_branch` | yes | branch that task PRs target |
| `task_ci_workflow` | yes | workflow that checks task branches |
| `release_workflow` | yes | workflow that releases |
| `staging_branch` | yes | staging branch |
| `production_branch` | yes | production branch |
| `hosts.<name>.checkout` | yes, one host at least | checkout path on that host; relative paths start at the host's home |
| `size_ceilings` | no | project file that lists file size ceilings |

## config.toml

Every table is optional. Missing tiers and roles take these defaults.

| Tier | Routes, in order |
| --- | --- |
| normal | Sol 6.2 medium, Sonnet 5.5 medium, Neon high |
| hard | Sol 6.2 xhigh, Opus 5.5 medium, Neon xhigh |
| top | Fable 5.2 medium, Astra 6.2 medium |

| Role | Default |
| --- | --- |
| planner | Fable 5.2 medium |
| orchestrator | Opus 5.5 medium |
| audit lead | Opus 5.5 medium |
| audit workers | Grok 4.7 high, Haiku 5.5 high, Luna high; list all four in `roles.audit_workers` to add Gemini Carbon high |

## Roadmap folder

Fleet keeps a project's tracking in `roadmap/` at the project root, with `roadmap/tickets/` inside.
It refuses to create the folder unless the root `.gitignore` ignores `roadmap/`.
