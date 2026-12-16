# Closed ticket retries

When a ticket lands in a batch, its own pull request can close without merging.
After the round and leases end, Fleet checks all remaining ownership records,
even when the issue is outside the sample or has no recorded PR. It logs
and forgets a closed or merged PR, a branch absent from the remote heads list,
a local ref confirmed absent on its host, an advisor checkout missing on
the loop host, a worktree Orca reports missing and a terminal Orca reports
gone. These checks retire the corresponding ownership records. A linked
batch alone never authorizes deletion of task work.

For a registered PR missing from the recent sample, Fleet also accepts a
closed or merged link with the same repository and PR number on the freshly read issue.
A PR missing from both sources, a failed lookup or an unavailable host leaves
the affected record in place. Fleet stores the retry time in the project
database and skips numbered issue reads for this cleanup for 15 minutes between
attempts. After three unresolved attempts the next check raises one cleanup
decision naming each remaining resource and why Fleet kept it. An unchanged
reason keeps the same decision across retries. After a loop restart, Fleet
keeps any existing decision until the next probe refreshes it. Once the
last record clears, the next check drops the decision.
A reopened ticket or new lease can resume work immediately.

A refused terminal close keeps the checkout and local branch on that host.
Fleet still tries the other terminals and reports the refusal separately
from an unreachable host.

For a ticket closed without a merge, `fleet cleanup` counts commits outside the
configured base branch on `origin` and lists these heads as `unlanded` with the commit
count. This step keeps them in place even with `--act`. A head
must be on both the local `origin/<base>` and the base as `origin` has it now,
read again after the wait for other claimants; a base rewound meanwhile keeps
everything until the next run. Protected branches are skipped. When the ticket was closed as not
planned, they also do not trigger a cleanup decision. A worktree with local
changes keeps all of its ticket's resources, including terminals, and so does a checkout that
still exists after Orca stopped listing it or an advisor checkout with changes
beyond the Fleet marker. Fleet reads ledger ownership and leases again after
its last check and before each removal, and stops if another ticket has claimed
a resource. Just before removing a checkout or deleting a local branch, Fleet
reads its head and local changes again after its terminals close. It removes only the head
that passed the base check, even when the branch was published later. A changed or
unreadable head or new changes stop the ticket's cleanup and keep its remaining records.
Before any action, each present worktree and local branch must sit at the head Fleet recorded
or the branch head on GitHub; otherwise nothing is touched. A final read that no longer finds,
matches or reads a checkout or branch also stops the ticket's cleanup. Only this cleanup retries
a refused `git branch -d` with `origin/<base>` as the upstream. Fleet can fetch a missing remote head by commit ID for the count
without updating refs. A failed lookup, fetch or count still needs attention.

## Branches

After those steps `fleet cleanup` looks at each `task/**` branch on GitHub, in the
main checkout or in the ledger whose ticket closed without a merge. It finds the
ticket from the ledger, or from the branch name when the ledger has no row. It
never considers the base, staging or production branch, `main`, `staging`, or a
branch whose own pull request merged.

Fleet lists and keeps a branch when its ticket has a live lease or a merged pull
request, the branch has an open pull request, a worktree has it checked out,
another open or leased ticket claims it, or another host records it. Otherwise it
counts the commits on the local and remote heads that are outside the base branch
as `origin` has it now, and keeps the branch when it cannot read that base. With `--act` it writes a branch with such commits to
`roadmap/tickets/<n>/branch.bundle` in the main checkout, runs `git bundle verify`,
checks that the bundle lists each of those heads and restores them in a temporary
repository that holds only the base history. A bundle that holds
other heads, or needs commits no longer on the current base, or is damaged, is never reused or
replaced; the next one is `branch-2.bundle`. Fleet then
repeats the claimant, ticket, lease, pull request and worktree checks, then deletes
the remote and the local branch, each only at the head it read and the local one
only while no worktree has it checked out. A base rewound meanwhile, or a head that
moved or appeared, keeps what exists and its ledger rows. A failed step keeps
what is left, is reported and makes the command exit 1; a rerun reuses the bundle.

Restore a branch from the main checkout with
`git fetch roadmap/tickets/<n>/branch.bundle refs/heads/<branch>:refs/heads/<branch>`.
A head that was only on GitHub is listed as `refs/remotes/origin/<branch>`;
`git bundle list-heads <file>` shows the names.

With `--act` Fleet forgets the ledger rows of a deleted branch, and each row of the
branch whose own remote branch, local branch or worktree is confirmed absent, even
when it keeps the rest. The cleanup decision clears once no other record is left. An unreachable host or a failed
lookup is not absence and keeps the rows.
