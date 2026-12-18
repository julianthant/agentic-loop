# Ticket outcomes

Fleet keeps one outcome for every ticket a coder worked on, so the rounds and time a ticket took can be
compared across tiers, routes and `Skills:` lines after the ticket's round and its events are gone.

## What is recorded

- **Sessions.** Every coder session is logged when its lease opens or changes hands: its route, its
  tier and its start time. The log is never pruned. Reviewer and advisor sessions are not logged.
  Sessions are keyed by issue alone, because each project has its own database.
- **Red CI rounds.** Each task CI round that fails adds one. The total runs across tiers, and a
  `Resets: CI count` ruling or a [failure ladder](failure-ladder.md) step does not lower it.
- **The close.** When the loop sees the ticket closed it records the close time, the ticket's kind,
  its `Skills:` line and whether its pull request merged.

The `Skills:` line is read from the issue body as it stands at close, not as first published.
`Skills: none` is kept as the value `none`. A ticket with no `Skills:` line has no value.

A ticket that is reopened and worked again keeps its sessions and red rounds. Its outcome is hidden
while it is open and its close time moves to the next close. A merge that tracking reports after the
close updates the outcome without moving the close time. `fleet release` requeues a ticket and is not
a close, and neither is a ladder end: the `failed` label holds the open ticket, so its outcome waits for
the operator to close it.

A ticket closed before any coder session has no outcome. If the loop cannot write an outcome, it logs
the error, carries on with the closed ticket's cleanup and records the close on a later check.

A store from before this record gains it on its next open. Sessions and red rounds still on record are
carried over; a carried session whose lease and round are both gone has no tier.

## Read the outcomes

`GET /api/outcomes?repo=<owner/name>` returns `{"outcomes": [...]}` with the tickets closed in the last
30 days, oldest close first. `since=<epoch seconds>` sets the start of the window.

Each outcome has:

- `issue`, `kind`, `skills`
- `tier`: the tier of the last session that has one
- `routes`: every coder route used, in first-use order, and `route`: the last one
- `sessions`: the number of coder dispatches; a terminal change inside one dispatch does not add one
- `ci_rounds`: red task CI rounds
- `fix_verdicts` and `reviews`: FIX verdicts and all verdicts recorded for the ticket
- `started_at` and `closed_at`: the first session's start and the close, in epoch seconds
- `merged`

No token count and no cost is recorded.

## The roadmap panel

The roadmap page shows an Outcomes panel for the selected project in its Outcomes section, the last one on the page. It reads `/api/outcomes` when the page loads and every 30
seconds. For the last 7 or 30 days it shows one row per tier and final coder route with the tickets
closed, the median red CI rounds, the median FIX verdicts and the median time from the first coder
session to the close. A ticket with no recorded tier is grouped under `no tier`. With no ticket closed
in the window it says so. Below the medium breakpoint each tier and route is a card that shows its own metrics, so the route stays beside its numbers on a phone.
