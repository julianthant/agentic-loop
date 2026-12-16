# Review findings

A reviewer ends each blocker in a FIX verdict with `Checkable: yes (<lint | test | guard | evidence script>)`
or `Checkable: no`. Fleet keeps every verdict, so the tags show which blockers a deterministic check
could have caught before review.

## List the blockers

Run `fleet findings list` from the project checkout, or with `--project`.

- `--since <days>` sets how far back to read. The default is 7.
- `--full` prints whole blockers. Without it each blocker is cut to its first 240 characters.

The verb prints one JSON object:

- `days`: the window read.
- `verdicts`: the number of FIX verdicts in the window.
- `counts`: blockers per check, most frequent first. A `yes` tag counts under its check, or under
  `unnamed` when it names none. A `no` tag counts under `no`.
- `blockers`: one entry per blocker with its `issue`, short `sha`, `tier`, `recorded_at`, `checkable`,
  `check` and `text`.

Only FIX verdicts are read. A blocker is a numbered item before `Non-blocking findings:` and
`Post-merge checks:`. A numbered item with no tag, and a FIX verdict with no numbered item, is listed
as `untagged` and is never dropped. A check name is kept as the reviewer wrote it, up to the first colon.

## Start the findings session

`fleet findings start` starts one session on `roles.orchestrator` in the project checkout. It holds no
lease. A second start on the same UTC day finds the first session.

The session is read-only. It loads the `correct` skill for two steps: grouping the blockers into
classes, where a class counts once it has happened twice, and choosing the highest level that would
prevent each class. Its final report gives each class with its issue numbers, the level chosen, the
check that would have caught it and where that check would live. It publishes no ticket; the fix and
its proof belong to the tickets the orchestrator writes from the report.
