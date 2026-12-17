# Fleet settings

Open **Fleet settings** in the Roadmap header. The dialog covers every project on this Fleet host. Saving does not start Fleet or change the GitHub board.

- **Concurrent tickets per project** counts each ticket once from its first worker reservation through CI, review and landing. A second role on a ticket uses another worker seat but no extra ticket slot. Blank means unlimited. Zero holds new starts. Lowering a project limit lets active tickets finish and holds new starts until the project has room. Manual starts respect the same limit.
- **Active accounts** controls which accounts can receive workers. Unchecking an account retains its limits. Set the worker count for each account or each configured model family. A zero limit blocks new seats. Existing usage thresholds, model rules and weighted capacity still apply.
- **Handoffs** appear when a limit falls below current use. To go from five workers to two, select the three workers to move. Review each project, issue number, role and route. Only those specific sessions receive the request. Advisors and reviewers without a coder lease finish in place because they cannot use the worker handoff command. They still occupy seats.

Enter the [operator token](rounds.md#resource-custody) and choose **Save changes**. Use loopback or an encrypted connection. The server needs the separate operator token digest to accept a save. Without it, settings are read-only. The page clears the token field on submission.

If the roster or the settings changed, reload and review the current choices. Fleet reads saved limits on each tick. While paused, it sends no handoff prompts. When running, it asks selected workers to finish their current step and write a handoff. If another eligible account has no room, the worker waits. A replacement session never inherits an earlier selection. If Fleet needs a new choice, the header shows the number of handoffs needed.

## Defaults and recovery

Fleet keeps account definitions, model families and default limits in the machine's `config.toml`. It writes only changed limits, disabled accounts and selected session identifiers to a private `worker-settings.json` beside it. Settings follow the host across project switches. An edit to one family leaves other families on their configured defaults.

**Reload** discards unsaved edits. **Restore defaults** previews the current machine limits and removes project caps for the displayed projects. Review any handoffs and save to apply the reset. If the settings file is unreadable, the running loop reports a configuration error and keeps its last valid configuration. Repair the file on the host before editing again.
