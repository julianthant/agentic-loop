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
`fleet verdict PUSH|FIX --body-file <file>`, which records the verdict, posts it
and ends the reviewer session.

### Review attempts

Each ticket has at most one unsettled review attempt. The project store keeps its
head, the Orca request key, its owner (the coder's `fleet review` or the loop),
the outgoing reviewer it replaces, and whether a reviewer is bound to it. Both
paths claim the attempt before launching and bind the reviewer lease to it in
the same write. A retry adopts the attempt and replays its request, so a start
whose reply was lost binds the worker Orca already started. A proven refusal
releases only its own attempt. An attempt whose start may still be live survives
coder replacement, deletion and handoff, and `fleet done` waits for it. A delayed
caller whose attempt was replaced cannot bind its worker; it stops it instead.

### Verdicts

Fleet keeps one canonical verdict per SHA, accepted only from the reviewer lease
reviewing that SHA. It stores the reviewer, the attempt, the tier and the findings.
A submission for any other SHA is kept as evidence and never settles that SHA. A
retry by the same reviewer returns the canonical verdict, also after retirement
and without a branch lookup, and only that verdict is ever posted. Before the
first acceptance, trusted `REVIEW VERDICT` comments for the SHA from older Fleet
versions are adopted with their findings and URL; comments that disagree hold the
round for a decision. The canonical verdict is committed before it is posted. If
the reviewer dies before posting, the loop posts it after the reviewer stops,
reusing a matching comment that already landed. A coder that still holds its lease
gets one Orca mail per verdict; a failed mail never blocks recording.

### Settlement

The loop retires a reviewer only after Orca confirms it stopped and no saved
answer to its questions is waiting for delivery. A live reviewer gets the answer
first. A dead reviewer with such an answer, or a dead reviewer before its verdict,
is replaced in place on the same head, so the answer reaches the replacement; a
`Needs you` hold linked to that reviewer's answered question allows this, while
operator holds and unanswered links do not. Retirement routes the canonical
verdict once: FIX starts a coder round in the same worktree with `progress.md` and
the findings, and PUSH marks the ticket ready to land. The third FIX round on a
tier goes to the decision list instead.

Every routing step reads the task branch head from GitHub first: reviewer
admission and replacement, binding a reviewer after a slow start, UI clearance,
consuming a verdict at green CI, verdict routing and starting a FIX or CI coder
round. An unavailable head defers the step. A moved head holds the round with one
decision, also while a reviewer lease exists, and keeps the reviewer's custody.
