# Closed ticket retries

When a ticket lands in a batch, its own pull request can close without merging.
After the round and leases end, Fleet checks all remaining ownership records,
even when the issue is outside the sample or has no recorded PR. It logs
and forgets a closed PR, a branch absent from the remote heads list, a worktree
Orca reports missing and a terminal Orca reports gone. These checks only change
the ownership ledger. A linked batch alone never authorizes deletion of task work.

For a registered PR missing from the recent sample, Fleet also accepts a
CLOSED link with the same repository and PR number on the freshly read issue.
A PR missing from both sources, a failed lookup or an unavailable host leaves
the affected record in place. Fleet stores the retry time in the project
database and skips numbered issue reads for this cleanup for 15 minutes between
attempts. After three unresolved attempts the next check raises one cleanup
decision naming the remaining resources. The same decision stays open across
retries. Once the last record clears, the next check drops the decision.
A reopened ticket or new lease can resume work immediately.
