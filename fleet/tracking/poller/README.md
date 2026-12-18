# GitHub poller

Pass loaded project configs and a `GitHubTransport(token)` to `Poller`. Tracking owns the token
and supplies the poller's stop event. `run(stop)` polls each project independently until the event
is set. `poll()` performs one pass over due projects, and `poll(repository)` selects a single project.
Provide a clock returning Unix seconds and a transport returning `Response(status, headers, data)`
to drive polling without a network connection.

`snapshot(repository)` returns one sample per source. Issues, pull requests, workflow runs and
milestones use numeric keys. Each milestone also carries `tickets` (`open` and `closed` counts of Task and Bug issues, from search totals), recounted only when the milestone or its GitHub counters change; it is absent when the search is unavailable. Branch heads map branch names to commit SHAs. The issue and pull
request samples include all open records and up to 100 recently updated records. Workflow runs
include the newest 100 repository runs and up to 100 runs per configured release workflow
on each release branch. With multiple workflows, each also gets one page of up to 100 pull request
runs per distinct head commit of open pull requests into those branches. The poller reuses the
pull request sample and matches each run by pull request number, base and head commit. Issue details are keyed by issue number and contain card
fields from the configured board, the parent, sub-issues and blockers. When a detail read fails, the
detail sample keeps results that match the latest REST rows and reports the incomplete read.
Scheduled samples stay stale until their first good read and become stale again at 30 seconds.
Each project checks issue links with up to eight concurrent workers sharing the existing quota.
When the issue list is at least ten seconds old after detail reads, the poller reads the issue
delta again and joins changed rows to their details before publishing. A failed recheck keeps
the previous published list and its timestamp. Each scheduled source reports `duration_seconds`
after its first attempt. Issue timing covers the last feed read. Detail timing sums both passes
when a recheck finds changes and excludes the feed read.

Per-commit run lists share a cache of 128 commits per repository. Empty and active lists
expire after three seconds. Resuming a CI error report rechecks unfinished lists immediately.
A nonempty list of completed runs with conclusions stays usable at its original age until
eviction, restart or a newer repository poll showing a new workflow, attempt or changed result.
Such a poll also ends reuse inside the three seconds. `refresh=True` always reads GitHub again.

`status()` reports each project's next poll attempt, rolling hourly counted calls, REST 304s,
GraphQL points, GitHub's observed remaining quota and reset, and any shared cooldown. Each
budget's `points_last_hour_by_source` attributes the rolling-hour total to the read that spent it.
REST 304s spend zero points. A read whose first GitHub connection fails, before any request is
sent (refused connection, failed name lookup, no route), spends nothing but still
counts as a numbered issue read. Every other failed read, including one after sending or after
GitHub answers, spends its reserve. The
standard interval is three seconds. It widens to twelve seconds when either budget falls below
the floor and returns to three seconds after recovery. The poller stops sending requests for a
depleted budget or during a shared cooldown. Each authenticated REST 304 refreshes its cached
page without using primary quota. Scheduled issue-detail GraphQL reads use the issue's
`updated_at` and node ID to detect changes and also run for unresolved queries and card
invalidations. Sub-issues and blockers use conditional REST pages. A REST link failure can retry
without repeating a successful GraphQL detail read.

For open issues, each poll takes same-repository blocker states from the issue sample,
including closures and reopens in the final delta. An unchanged issue needs a REST
recheck only when a blocker belongs to another repository, is absent from the sample,
or the dependency summary reports more links than were returned. These rechecks run
at most once every six minutes per dependent. A failed recheck keeps known blockers
marked stale until the next successful refresh or the sample resolves them all.
Changes to the issue version, summaries or card revision still refresh links immediately.

Conditional requests still add request traffic. Several active projects on one token can
trigger GitHub's secondary rate limit even when most REST responses are 304s. The poller honors
retry instructions and reports a shared cooldown in `status()`.

Numbered issue reads use the same REST and GraphQL budgets if the issue falls outside the current
list. After the initial open and recent issue lists and repository comment history, each
poll reads changes from the two repository feeds. Each feed keeps its own since URL and ETag
while idle and advances only after all pages succeed. Each window starts `OVERLAP` (60) seconds
before the poll that last changed the feed, because GitHub's lists can show a write tens of seconds
late; rows merge by number or comment id, so a repeated row changes nothing. Hourly full reads
repair missed updates and deletions. Tracking does not wait for them to show an open issue the
list lacks: an open parent, blocker or sub-issue in the same repository that the list does not
hold is read directly, at most `CHASE_LIMIT` (10) a poll, under the `unlisted` caller and the same
REST budget; a budget refusal stops the reads until the next poll, and a number that is missing,
closed or a pull request is not read again for an hour, and a failed read waits a minute. An open issue read on demand, such as
the read `fleet ticket` asks for after publishing, joins the list at the next poll. After a budget refusal, the issue feed replays its missed window before
card scans and reconciles against the open and recent lists. If the recovered budget
only covers the delta, tracking publishes it and retries reconciliation on the next poll.
Ordinary numbered reads include up to the latest 1,000 cached comments. Forced
reads and cache misses still revalidate up to ten issue comment pages against the REST budget. A confirmed
local card write requests a targeted detail refresh on the next poll, including when the issue's
REST record stayed the same.

Cards added, edited or removed outside Fleet can leave the issue unchanged. Every 30 seconds
a new scan checks the board’s updatedAt via GraphQL. A change, an unavailable timestamp or the hourly
reconciliation triggers a conditional Project Items REST scan (up to ten pages of 100 cards).
Each 30-second cycle reads at most two item pages, continuing from the previous cursor.
That costs at most two REST points plus one for initial owner discovery. An unchanged
timestamp skips REST between reconciliations. The initial probe costs one GraphQL point
at the standard query cost. Only complete scans advance the baseline. Later scans request a targeted detail refresh for
each issue whose card changed. The credential needs access to the Project Items REST endpoint.
