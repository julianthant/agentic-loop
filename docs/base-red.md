# Waiting on the base

Fleet parks a red round as `Waiting on: base` without spending a retry. When
the base runs workflows, the [landing rules](rounds.md) compare the exact
workflow files and job names.

For a base with no observed workflow runs, Fleet also checks ordinary coder
rounds. Every failed job must identify failing test files in its annotations
or test output. A missing job, incomplete error report, unmatched required
check or file changed by the task leaves the failure with the coder.

Fleet compares the task head with its Git merge base and uses either source
of evidence.

- The newest completed full-suite verdict on that commit or its ancestors
  must be a failure listing every failing path. A pass supersedes older
  failures. A verdict on the merge base takes precedence over peers.
  An older pass cannot rule out a later regression during a suite outage.
- Without a usable verdict, each failing path must also fail on two other
  task branches. Each branch's merge base must contain the task's merge
  base, and its diff must leave that path untouched. Repeated runs on one
  branch count once.

Fleet posts the paths and proof once on the issue. One coder resumes when
a later full suite passes or reports those paths newly green, or when a
later task run on a newer base passes the same workflow jobs with those
files untouched. A missing or skipped job cannot release the hold.
