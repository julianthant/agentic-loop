# Loop-owned task CI

After pushing the task branch, record the full commit SHA and next step in
`roadmap/tickets/<n>/progress.md`. Run `fleet done --pushed <sha>` from the
ticket worktree. Fleet checks that the note names the SHA and that GitHub shows
it as the tip of the ticket branch. It releases the coder lease and closes
the session. Repeating the same completion leaves the round as it is.

The loop reads task CI for that SHA and branch. Red CI starts another coder on the same tier
in the same worktree and includes the progress note and failed job errors in
the brief. Three red rounds on the tier put the ticket on the decision list.
Other completed runs that cannot clear CI, such as a cancelled run, put the
ticket on the decision list immediately. An explicit `fleet release` discards
the saved round and requeues the ticket.

Run `fleet done --blocked <reason>` to end the session and put the reason on
the decision list. A coder whose session disappears before `fleet done` can
be restarted in the same round. Tickets using the existing workflow keep
their coder lease until the coder explicitly hands off the round.

## Loop-routed review

Green task CI on the handed-off head starts one reviewer in the saved
worktree on the same host. The reviewer's model differs from the last coder's
model unless no other seat is free, which is the same-model fallback. A UI ticket
skips review: green CI marks it ready to land. The reviewer finishes with
`fleet verdict PUSH|FIX --body-file <file>`. That command posts the verdict
comment, records the verdict, SHA and findings, and ends the reviewer session.

Fleet records one verdict per SHA. A retried or conflicting delivery returns
the verdict already recorded. The reviewer lease stays until the loop confirms
the reviewer stopped, and no coder round starts before that. A reviewer that
dies without a verdict is replaced in place on the same head, so its answered
questions still reach the replacement. If the task branch moves past the
handed-off head, the ticket goes to the decision list instead of review.

A FIX for the current head starts a coder round in the same worktree. Its
brief carries `progress.md` and the findings. A PUSH marks the ticket ready to
land and starts nothing. A verdict for any other SHA is recorded but routes
nothing. The third FIX round on a tier puts the ticket on the decision list
instead of starting a coder. A coder still on the old workflow can run
`fleet review` while it holds its lease. Both paths take the ticket's review
claim before launching, and `fleet done` waits until that claim is released,
so the two never seat reviewers for the same head. A verdict the old workflow
recorded before the handoff routes the round as soon as CI is green.
