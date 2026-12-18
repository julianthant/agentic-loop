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
