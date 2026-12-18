# Install

[INSTALL.md](../INSTALL.md) installs fleet on a new host, step by step, and is safe to run again.

## Roadmap without workers

Use `fleet install --roadmap-only` with the project roots, then load the printed launchd entry. For a foreground session use `fleet serve --roadmap-only` with the same roots. Both commands default to localhost. Tracking continues to read GitHub and Roadmap can save local settings and ticket selections. The server rejects project starts and operational writes. It starts no scheduler and sends no release alerts. Stop any existing loop separately before switching modes.

To resume scheduling, reinstall with the same roots and connection settings, omit `--roadmap-only` and reload the entry. Check the global pause setting and each project's selections before starting work.

## What runs where

- launchd on the main host keeps one service alive: `fleet serve`, from the entry that
  `fleet install` writes from `packaging/launchd/fleet-serve.plist`. The template holds no machine
  paths; `fleet install` fills in this checkout's `bin/fleet`, the PATH it was run with, the
  project roots, the serve flags and the log path. It prints the `launchctl` command to load the
  entry and runs nothing itself. `fleet uninstall` removes the entry and prints the command that
  stops the service.
- Every 10 seconds the service reads the loop's last check. When it is over 2 minutes old, or no
  check has run, it opens one Orca tab titled `fleet loop` running `fleet loop` for the served
  roots, and records that outage so it opens no second tab for it. A failed open is retried.
- The service lists each staging or production branch whose newest finished run failed, and sends
  the registered orchestrator terminal (or else a tab titled `orchestrator`) one message per red run. A rerun of the
  same run sends nothing. A green run on the branch takes it off the list. The list and the wakes
  are kept in the machine's `accounts.sqlite3` with the other checks.
- When `release_workflow` lists two or more workflows, the service also checks open pull requests into
  staging or production. It checks the newest finished run of each listed workflow on the current
  head commit. Closing the pull request removes it from the alert list. The service
  sends the orchestrator one message per pull request, head commit and run attempt
  when any of them failed. A second red workflow on the same attempt sends nothing; a rerun or a new
  push that fails again sends one more. One name, even in a list, adds no pull request reads or alerts.

## Health

Run `fleet health` for a read-only check of the service, GitHub sync, loop, configuration, local databases and workers.
It also names any served checkout whose fast-forward was skipped or failed twice in a row, until a pull succeeds.
Use `roadmap health` to check just the server, code and GitHub tracking. Both commands support `--verbose` for
all checks and `--json` for automation. Exit codes are 0 for healthy, 1 for degraded and 2 for critical.
The Roadmap header opens the same Fleet report and refreshes every 30 seconds.

Checks fall into four groups: Service, Loop, GitHub and Accounts. A group is as healthy as its worst check, and the
report leads with how many groups are healthy. An unhealthy group names each failing check and its recovery.
Expired leases, stuck tickets, unconfirmed replacements and failed handoffs are ticket alerts. They never change the
status or exit code. `fleet health` counts them on one line, `--verbose` lists them, and `--json` returns them in `alerts`.
Roadmap shows each one on its ticket: a late lease in the Worker column and the rest as a Fleet warning.

Roadmap-only mode expects the scheduler to be off. An enabled loop still needs a recent heartbeat while paused.
A possible orphan means an old, unsettled worker dispatch has no matching live lease. Verify the worker in Orca
before taking action. Availability uses the last account readings. Configured slots show limits.
Admission also depends on routing and available capacity. The report never starts a loop, requests a check or repairs a database.
