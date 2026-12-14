# Force-land one ticket

Use this command when the operator accepts the risk of merging without required checks.
The GitHub CLI must have admin access, and admin enforcement must be off for the base branch.
Fleet leaves branch protection and review verdicts unchanged.

Set up the separate operator token as described in [operator custody](rounds.md#resource-custody).
Restart `fleet serve` after setup or rotation so it registers the digest in the project database.
Keep `FLEET_OPERATOR_TOKEN` in a private operator shell. From the loop host's project checkout, run

```sh
fleet force-land 123 --reason "CI provider outage during incident recovery"
```

The reason is public. Fleet refuses worker sessions, tickets with leases, another ticket's
landing slot, conflicts and unknown mergeability. It checks the task branch, repository,
base and recorded head, posts the reason once for that PR and head, adds the closing
reference if missing, makes a draft ready and requests an admin merge pinned to the SHA.

After a timeout, repeat the same command. Fleet checks for an existing merge before
writing again. Once GitHub confirms the merge, Fleet settles the round, updates the card
and runs the usual cleanup. Check the JSON receipt for resources that need another cleanup pass.
