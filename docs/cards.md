# Board status

The project’s Status field needs Todo, Blocked, Active, Waiting, Held and Done. A board that still has `In Progress` instead of `Active` works as is: Fleet writes `In Progress` wherever it means Active until migration renames that option. Fleet checks every other requested option by name and refuses a missing one. The loop updates changed fields on each check, including while starts are paused.

The first matching row determines the displayed status.

| Status | Condition |
| --- | --- |
| Done | The issue is closed. |
| Held | The operator applied `held`, the legacy `later` label is present, or the [failure ladder](failure-ladder.md) applied `failed`. |
| Blocked | An open blocked-by link exists. |
| Active | CI, review or landing is in flight, even if the previous coder left a wait in Step. |
| Active | The wait is for a review, and a reviewer is working on the ticket's current head. |
| Waiting | The round or card step records a `Waiting on:` reason. |
| Active | A coder or reviewer lease is live. |
| Todo | No earlier condition applies. |

A review wait is `Waiting on: review`, with or without an explanation. It stays Waiting when the text also names a decision, another issue or a pull request other than the ticket's own, or while the reviewer is queued, idle, stale, exited or on an older commit. If the current head or the ticket's pull requests cannot be read, the loop logs it and leaves the card and labels unchanged until the next check. The ticket's own pull request is the open one linked to the issue. With none linked, it is an open pull request from the ticket's branch at the reviewed commit. A linked open pull request whose head tracking does not supply leaves the ticket Waiting. When the reviewer leaves, the card returns to the status its step gives.

A wait carries one label. Fleet uses `wait:operator` for decisions, `wait:host` for hosts and machine names, `wait:ci` for CI, `wait:ticket` for issue references and `wait:evidence` for other evidence such as a recurrence or a traced failure. Leaving Waiting clears the wait label. Fleet mirrors valid `Tier:` and `Kind:` lines into `tier:*` and `kind:*` labels.

Run `fleet cards migrate --project <owner/repo>` to update open cards. It first renames `In Progress` to `Active` in place, keeping every option ID so existing cards keep their values, and prints `Status: In Progress → Active`. It skips the rename when `Active` already exists and refuses before any card write if an option lacks its ID or GitHub does not confirm the same IDs. It then prints changed tickets and reports failures by number. It confirms `held` before removing `later`. After correcting any missing options or cards, run it again. An up-to-date project produces no output.

To release an operator hold, remove the hold label. The next check recomputes the status. Ordinary readiness checks still apply.
