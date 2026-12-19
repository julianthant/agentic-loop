# Uncertain replacements

`fleet restart`, loop account switches and `fleet reroute` start a new coder only after the old one is proven stopped.
When Fleet cannot prove that, it starts nothing and records the old coder as an uncertain replacement. `/api/loop` lists
it under `uncertain_replacements` with its reason, and every later action on that coder waits until the hold is cleared.

## How a hold clears

- **The loop.** Each check asks Orca about every held coder, including one whose lease still names it. Once Orca
  reports the terminal disconnected or unknown and its worktree's terminal list no longer names its handle or pane on its
  execution host, the loop records the exit and clears the hold. The next restart then goes ahead without a close.
- **`fleet release <n> --reason <text> --request <id>`.** The release applies the same proof to the held coder. When
  the terminal is gone it records the exit, drops the lease and finishes the release without touching Orca. While Orca
  shows the terminal connected, or still lists it, the release refuses and keeps the lease: close the terminal with
  `orca terminal close --terminal <handle>` and run the same command again.
- **`--stopped`.** When Orca cannot answer at all, the release refuses and names this flag. Adding it records the
  operator's confirmation that the terminal is closed. It is still refused while Orca lists the terminal, so two coders
  never share a worktree.

Rerunning a release with the same `--request` resumes it, so a release that failed on an earlier version finishes once
the hold can be cleared.

## Model drift

When a live coder or reviewer reports a model other than its lease route's model, the loop records that the session's
account does not serve the route's model and replaces the session through the paths above. A coder restarts from its
progress file on another account on its host, as a loop account switch. A reviewer is replaced in place on the same
head, as a dead reviewer is. Neither replacement starts until the old session is proven stopped.

The record lives in the accounts database, keyed by host, agent, account and model. Every seat pick skips that account
for that model, with the reason `does not serve <model>`; other models on the account stay eligible. It clears when a
session on that account reports the model, or 24 hours after it was written. `/api/loop` lists the live records under
`unserved_models`, and `fleet health` shows each as an Accounts check. Fleet never writes the machine config.

When re-seating cannot fix the drift, the session keeps running and the loop lists one `model_drift:<role>` decision
whose reason ends `not re-seated:` and names why: no other account of that agent on the host serves the model, the third
reviewer has run on the head, or the account serves the model in another session.
