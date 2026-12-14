# Board status

Configure the project’s Status field with all six options before rollout. Fleet checks the requested option by name and refuses a missing option. The loop updates changed fields on each check, including while starts are paused.

The first matching row determines the displayed status.

| Status | Condition |
| --- | --- |
| Done | The issue is closed. |
| Held | The operator applied `held`, or the legacy `later` label is present. |
| Blocked | An open blocked-by link exists. |
| Active | CI, review or landing is in flight, even if the previous coder left a wait in Step. |
| Waiting | The round or card step records a `Waiting on:` reason. |
| Active | A coder or reviewer lease is live. |
| Todo | No earlier condition applies. |

A wait carries one label. Fleet uses `wait:operator` for decisions, `wait:host` for hosts and machine names, `wait:ci` for CI, `wait:ticket` for issue references and `wait:evidence` for other evidence such as a recurrence or a traced failure. Leaving Waiting clears the wait label. Fleet mirrors valid `Tier:` and `Kind:` lines into `tier:*` and `kind:*` labels.

Run `fleet cards migrate --project <owner/repo>` to update open cards. It prints changed tickets and reports failures by number. It confirms `held` before removing `later`. After correcting any missing options or cards, run it again. An up-to-date project produces no output.

To release an operator hold, remove the hold label. The next check recomputes the status. Ordinary readiness checks still apply.
