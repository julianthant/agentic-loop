# Skipping task CI for one head

From the operator's shell, with `FLEET_OPERATOR_TOKEN` set as for [resource custody](rounds.md#resource-custody), run
`fleet skip-ci <n> --reason "<why>"` while the ticket's handed-off head waits on task CI. Tracking checks the operator
token, posts `Task CI skipped for review on <sha>` with the reason on the issue, signed `Posted by Fleet`, then records the skip for that commit.
The loop's next CI check treats the head as green and starts its review. A repeat for the same head posts nothing
more, and reuses a trusted comment already on the issue if the first run stopped before recording. It keeps and
prints the published reason, even if you give another one.

The skip covers only that commit: a new push needs task CI or a new skip. It never waives landing CI, and it refuses a UI ticket,
because green task CI is what clears one. If the ticket becomes a UI ticket after the skip and before its review
starts, the loop drops the skip and waits for task CI on that head. A worker or reviewer lease cannot run it.
