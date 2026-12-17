# Fleet settings

Open **Fleet settings** in the Roadmap header. The dialog covers every project on this Fleet host. Saving does not start Fleet or change the GitHub board.

- **Concurrent tickets per project** counts each ticket once from its first worker reservation through CI, review and landing. A second role on a ticket uses another worker seat but no extra ticket slot. Blank means unlimited. Zero holds new starts and requests handoffs for all eligible sessions. Manual starts respect the same limit.
- **Active accounts** groups accounts by the agent in the machine configuration. Each checkbox controls whether that account can receive workers. Unchecking an account retains its limits. Set the worker count for each account or each configured model family. A zero limit blocks new seats. Existing usage thresholds, model rules and weighted capacity still apply.

### Manage a plan

Set `plan` on each account in the private machine configuration using its verified subscription name, for example `plan = "Plus"`. Update the name when the subscription changes. Accounts without this field keep their individual controls under **Plan unavailable**.

Each agent has separate plan controls. The checkbox enables or disables the accounts in that group. **Per account** applies the same limit to each current member, including disabled accounts. Family limits apply only to members with that family. **Mixed** means the values differ. Adjust individual rows before saving to keep exceptions. The saved settings still apply per account, so newly added accounts start with their own defaults.

## Choose sessions to hand off

Edit the limits and choose **Save changes**. If no handoffs are needed, Roadmap saves immediately. Otherwise a popup lists the affected tickets, accounts, roles and routes. To reduce five running sessions to two, choose three sessions and select **Confirm and save**. **Cancel** returns to the edited limits without saving or asking anyone to hand off. Fleet never substitutes another worker for a selected session.

- For a project limit, the selected coders finish their current step, save progress in `handoff-coder.md` and run `fleet done --project-handoff`. Each saved handoff frees one ticket slot. Fleet resumes the ticket in its worktree when there is room. Only tickets with one active coder and no other worker can pause this way. Tickets in CI, review or landing still count. If too few sessions can pause, Roadmap shows how many slots still need to clear.
- For an account limit, selected workers hand off to another eligible account when it has room. A project handoff also frees an account seat, so choose those sessions first. Advisors and reviewers without a coder lease finish in place and still occupy seats.

## Local access

Open Roadmap directly on the Fleet host at `localhost` or `127.0.0.1`. By default, you can save settings there without entering a password or API key. Other users and processes on that machine can also change these settings. Forwarded and remote requests do not get local access.

The service still checks any configured API token. The local Roadmap page supplies it automatically. If the server explicitly requires an [operator token](rounds.md#resource-custody), enter it when saving. Remote settings are read-only without that separate operator credential.

If the roster or the settings changed, reload and review the choices. Fleet reads saved limits on each tick. While paused, it sends no handoff prompts. If Fleet needs a new choice, the header shows the number of handoffs needed.

## Defaults and recovery

Fleet keeps account definitions, model families and default limits in the machine's `config.toml`. It writes only changed limits, disabled accounts and selected session identifiers to a private `worker-settings.json` beside it. Settings follow the host across project switches. An edit to one family leaves other families on their configured defaults.

**Reload** discards unsaved edits. **Restore defaults** previews the current machine limits and removes project caps for the displayed projects. Review any handoffs and save to apply the reset. If the settings file is unreadable, the running loop reports a configuration error and keeps its last valid configuration. Repair the file on the host before editing again.
