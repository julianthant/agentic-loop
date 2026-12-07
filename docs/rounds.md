# Loop-owned task CI

After pushing the task branch, record the full commit SHA and next step in
`roadmap/tickets/<n>/progress.md`. Run `fleet done --pushed <sha>` from the
ticket worktree. Fleet checks that the note names the SHA and that GitHub shows
it as the tip of the ticket branch. It releases the coder lease and closes
the session. Repeating the same completion leaves the round as it is.

The loop reads task CI for that SHA and branch. Green CI leaves the ticket
ready for a later review step. Red CI starts another coder on the same tier
in the same worktree and includes the progress note and failed job errors in
the brief. Three red rounds on the tier put the ticket on the decision list.
Other completed runs that cannot clear CI, such as a cancelled run, put the
ticket on the decision list immediately. An explicit `fleet release` discards
the saved round and requeues the ticket.

Run `fleet done --blocked <reason>` to end the session and put the reason on
the decision list. A coder whose session disappears before `fleet done` can
be restarted in the same round. Tickets using the existing workflow keep
their coder lease until the coder explicitly hands off the round.
