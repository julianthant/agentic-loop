# GitHub poller

Pass loaded project configs and a `GitHubTransport(token)` to `Poller`. Tracking owns the token
and supplies the poller's stop event. `run(stop)` polls each project independently until the event
is set. `poll()` performs one pass over due projects, and `poll(repository)` selects a single project.
Provide a clock returning Unix seconds and a transport returning `Response(status, headers, data)`
to drive polling without a network connection.

`snapshot(repository)` returns one sample per source. Issues, pull requests, workflow runs and
milestones use numeric keys. Each milestone also carries `tickets` (`open` and `closed` counts of Task and Bug issues, from search totals), recounted only when the milestone or its GitHub counters change; it is absent when the search is unavailable. Branch heads map branch names to commit SHAs. The issue and pull
request samples include all open records and up to 100 recently updated records. Workflow runs
include the newest 100 repository runs and up to 100 runs of the configured release workflow
on each configured release branch. Issue details are keyed by issue number and contain card
fields from the configured board, the parent, sub-issues and blockers. When a detail read fails, the
detail sample keeps results that match the latest REST rows and reports the incomplete read.
A sample stays stale until its first good read and becomes stale again at 30 seconds.

`status()` reports each project's next poll attempt, rolling hourly counted calls, REST 304s,
GraphQL points, GitHub's observed remaining quota and reset, and any shared cooldown. Each
budget's `points_last_hour_by_source` attributes the rolling-hour total to the read that spent it.
REST 304s spend zero points. The
standard interval is three seconds. It widens to twelve seconds when either budget falls below
the floor and returns to three seconds after recovery. The poller stops sending requests for a
depleted budget or during a shared cooldown. Each authenticated REST 304 refreshes its cached
page without using primary quota. Scheduled issue-detail GraphQL reads use the issue's
`updated_at` and node ID to detect changes and also run for unresolved queries and card
invalidations. Sub-issues and blockers use conditional REST pages. A REST link failure can retry
without repeating a successful GraphQL detail read.

Conditional requests still add request traffic. Several active projects on one token can
trigger GitHub's secondary rate limit even when most REST responses are 304s. The poller honors
retry instructions and reports a shared cooldown in `status()`.

Numbered issue reads use the same REST and GraphQL budgets if the issue falls outside the current
list. Comment reads are on demand, share the REST budget and cache up to 128 demand pages per
project for conditional validation. Each issue's comment read is limited to ten pages. A confirmed
local card write requests a targeted detail refresh on the next poll, including when the issue's
REST record stayed the same.

Cards added, edited or removed outside Fleet leave the issue unchanged, so every 30 seconds the poller reads the Project's items (one GraphQL call per 100 cards, at most ten pages) and requests a targeted detail refresh for each issue whose card timestamp changed. The first scan only records a baseline.
Card scans share up to one quarter of the rolling hourly GraphQL limit across projects. Each scan
request also leaves the configured GraphQL floor available for issue details and on-demand reads.
