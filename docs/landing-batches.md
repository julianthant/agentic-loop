# Batch landing

Every project lands one ticket at a time by default. Batch landing is enabled per project by the
operator. Fleet keeps the mode in the project database, so editing `fleet.toml` never changes the
mode by itself. The [batch run](config/README.md#batch-run) describes each batch stage.

## Before you start

- Set `landing_mode = "batch"`, `landing_batch_prefix` and `landing_batch_workflow` in `fleet.toml`.
  A partial set does not load. The prefix cannot sit beneath the base, staging or production branch:
  `main/batch/` is refused and `main-batch/` loads.
- Run one loop per repository. A loop owns its repositories until it exits, also while paused. A second
  loop waits 30 seconds for that exit and then refuses to start. Drain and both switches need a running loop that lands
  the repository from exactly this checkout, even if another checkout shares its database, and under the
  same `repository` spelling and `base_branch` the loop started with. A restart refuses a second root once either root has batch
  mode set or saved. While a batch, drain or cutover is saved, the loop also refuses to start under another
  `repository` name, and while a batch mode is saved, with another `base_branch`: restore the old value and
  return to serial first. Restart the loop on this version before the first switch.
- Let only Fleet create branches under the prefix.
- Run the commands on the loop host in a private operator shell with `FLEET_OPERATOR_TOKEN`.

## Switch to batch

1. **Pause.** Set `[loop] paused = true` in the machine config and wait for one loop check.
   Ordinary starts, restarts and prompts stop.
2. **Drain.** Run `fleet landing drain`. The paused loop keeps advancing only the landing that is
   already in progress. Nothing new takes the slot.
3. **Check.** Run `fleet landing status` until `undrained` is empty. It lists the slot holder and
   every ticket that is still landing. A ticket that returns to its coder no longer counts,
   and one whose PR merged and closed it is settled while the loop stays paused. A ticket closed without a
   merge still counts until you reopen it or resume the loop.
4. **Switch.** Run `fleet landing switch batch`. Fleet refuses while anything is undrained, or when the
   checkout's `fleet.toml` does not set batch mode. It saves the settings with the mode.
5. **Resume.** Set `paused = false`.

### First batch with the cutover change

Use this when the pull request that adds the batch settings must itself land in the first batch.
Replace step 4 while the loop is still paused:

```sh
fleet landing switch batch --cutover 41 --head "$reviewed_sha" --with 42
```

- Fleet reads the settings and workflow names from the reviewed head. Everything else, including
  `task_ci_workflow`, still comes from the current checkout, so the head qualifies on its existing task CI.
- The first batch contains exactly the named tickets at the heads they had at the switch. Only those tickets are
  prepared, at those heads. If a head moves
  or a ticket does not qualify, nothing is cut.
- A named ticket may still be at its first handback (`ci_pending` or `ci_green`) with an independent
  `REVIEW VERDICT: PUSH` already on the issue for that head. While paused, the loop settles task CI and that verdict
  for the named heads only, so they reach `push` without a reviewer, a coder or a serial merge. Every other ticket
  stays paused. A red run, a missing or conflicting verdict, a hold or a moved head keeps that member out, and then
  nothing is cut.
- Repeating the same switch returns the saved cutover and changes nothing.
- The paused loop prepares, builds, checks and merges that one batch. It must pass the same required
  checks as any batch. There is no admin merge.
- When the cutover head is on the base branch and the checkout loads the same settings, the saved
  `phase` changes from `cutover` to `steady`. Restart the tracking service and the loop if
  `task_ci_workflow` changed, then resume. A waiting ticket checked only by the old workflow needs a new push.
- If the batch ends without the cutover head, no second batch is cut. Drain, then switch again with the
  new head or return to serial.

## Return to serial

1. Pause the loop and run `fleet landing drain`. The active batch finishes, including its saved halves.
2. When `undrained` is empty, run `fleet landing switch serial`.
3. Resume. Tickets that were waiting for a batch land one at a time. Each one takes the serial slot and is merged
   with the current base first, including a gate round handed back before or after the switch. Remove `landing_mode` from
   `fleet.toml` in a later change.

If an unmerged batch cannot finish, run `fleet landing drain --abandon <generation>` with the
generation from `fleet landing status`. Fleet closes only the recorded PR, and only
while its number, branch, head and base still match. It confirms the closure, records its branch and head under
`receipts.cleanup` and returns the members to the queue. It refuses another generation, a batch
that is merging or merged, one with an unconfirmed write, and missing or ambiguous PR evidence.

To cancel a drain, run `fleet landing switch` with the current mode.

## Receipts

`fleet landing status` prints the saved mode under `landing`: `mode`, `phase`, `revision`, `settings`
and, during a cutover, the pinned heads and the batch `generation`. Each change raises `revision`, and a
cut prepared under an older revision is refused. Batch receipts keep the push, pull request, merge,
members and cleanup for every generation.

If `fleet.toml` stops matching the saved settings, or its batch keys no longer load, the active batch finishes
on the saved ones and no new batch is cut. Restart, drain, abandon and the switch to serial still work. Fix
`fleet.toml` before the next restart once the project is serial. A cutover and every new task PR need a
`fleet.toml` that loads and names the running repository and base branch. Fleet refuses to start or recover
an active batch whose saved mode is missing or damaged. The loop raises a landing decision for a
waiting ticket. A batch that waits for more than 15 minutes raises one with its blockers.
