# Failure ladder

When an unleased round reaches three red task CI rounds or three FIX rounds on its tier, the loop
climbs one step without a ruling. Landing, gate and blocked rounds are not on the ladder.

1. **Advice.** The first limit on a tier lowers both counts to one, so `ADVISED_ROUNDS` (two) more
   rounds of each kind remain, and starts the next coder round with a brief that tells it to run
   `fleet escalate <n> --reason "<count> <kind> rounds on the <tier> tier at <head>"` before changing
   code. The advisor, its Diagnosis and the delivery to the coder follow the usual escalation path.
2. **Promotion.** When that budget is spent on the normal tier, the round moves to the hard tier with
   both counts at zero, and the next coder round starts on a hard seat in the same worktree.
3. **End.** When the budget is spent on the hard tier, the loop posts one issue comment that starts
   `Failed: Fleet ended #<n> on the hard tier at <head>.` and lists the red CI and FIX rounds per
   tier with the last CI run or FIX verdict link, the Diagnosis comments and the open tickets blocked
   behind this one. It then adds the `failed` label. The label holds the ticket like `held`: the loop
   starts nothing, releases any coder and advisor, publishes no decision, and the roadmap shows the
   ticket as Failed. Blocker links stay in place.

A coder-held hard round that fails twice after a Diagnosis ends the same way instead of raising an
after-advice decision. Each step is recorded per issue and tier in the project database's `ladder`
table and is safe to repeat; the end comment is posted once per head.

A trusted `Ruling:` with `Resets: CI count` or `Resets: FIX count` on line two still restarts the
count by hand and also restarts the ladder on that tier. To retry an ended ticket, remove the
`failed` label and post such a ruling. Set `failure_ladder = false` under `[loop]` in the machine
config to return to the decision list at each limit.
