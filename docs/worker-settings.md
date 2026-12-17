# Fleet settings

Open **Fleet settings** in the Roadmap header. The dialog covers every project on this Fleet host. Saving does not start Fleet or change the GitHub board.

- **Concurrent tickets per project** counts each ticket once from its first worker reservation through CI, review and landing. A second role on a ticket uses another worker seat but no extra ticket slot. Blank means unlimited. Zero holds new starts and requests handoffs for all eligible sessions. Manual starts respect the same limit.
- **Active accounts** controls which accounts can receive workers. Unchecking an account retains its limits. Set the worker count for each account or each configured model family. A zero limit blocks new seats. Existing usage thresholds, model rules and weighted capacity still apply.

## Choose sessions to hand off

Lower a limit from five to two and select the three sessions you want to hand off. Roadmap lists the ticket, account, role and route. It requires the exact number of eligible selections before saving. Fleet never substitutes another worker for a selected session.

- For a project limit, the selected coders finish their current step, save progress in `handoff-coder.md` and run `fleet done --project-handoff`. Each saved handoff frees one ticket slot. Fleet resumes the ticket in its worktree when there is room. Only tickets with one active coder and no other worker can pause this way. Tickets in CI, review or landing still count. If too few sessions can pause, Roadmap shows how many slots still need to clear.
- For an account limit, selected workers hand off to another eligible account when it has room. A project handoff also frees an account seat, so choose those sessions first. Advisors and reviewers without a coder lease finish in place and still occupy seats.

## Save changes

The [operator token](rounds.md#resource-custody) is a private password for changes to Fleet. Enter it and choose **Save changes**. Use loopback or an encrypted connection. Without the password hash on the server, settings are read-only. The page clears the token field on submission.

If the roster or the settings changed, reload and review the choices. Fleet reads saved limits on each tick. While paused, it sends no handoff prompts. If Fleet needs a new choice, the header shows the number of handoffs needed.

## Defaults and recovery

Fleet keeps account definitions, model families and default limits in the machine's `config.toml`. It writes only changed limits, disabled accounts and selected session identifiers to a private `worker-settings.json` beside it. Settings follow the host across project switches. An edit to one family leaves other families on their configured defaults.

**Reload** discards unsaved edits. **Restore defaults** previews the current machine limits and removes project caps for the displayed projects. Review any handoffs and save to apply the reset. If the settings file is unreadable, the running loop reports a configuration error and keeps its last valid configuration. Repair the file on the host before editing again.
