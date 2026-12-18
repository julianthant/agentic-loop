# Comment signatures

Fleet posts to GitHub as the operator's account, so every comment a Fleet command or the loop posts ends with a signature line after a blank line. A comment posted for a session names the agent from its lease route and its role, such as `Posted by Claude (coder)` or `Posted by Codex (reviewer)`: no model, account, host or terminal. A comment with no session behind it, such as a release reason, a force-land record, a blocker removal, a CI skip, a base-red notice or a full-suite bug update, ends with `Posted by Fleet`. Signed comments are posted by these commands and steps:

| Comment | Signature |
| --- | --- |
| `fleet verdict` review verdict and the loop's verdict publication | the reviewer |
| `fleet verdict DIAGNOSIS` | the advisor |
| `fleet escalate` request and hard-tier transition, `fleet ci rerun` audit | the coder |
| `fleet release`, `fleet force-land`, `fleet skip-ci`, `fleet ticket --unblock`, base-red notice, full-suite bug comment | Fleet |

The loop publishes a stored verdict with the route the reviewer's lease events recorded; if those events are gone it signs `Posted by Fleet`. Issue and pull request bodies Fleet writes are not comments and carry no signature.

Readers that compare a whole body or read its end remove one trailing signature first. Readers of a first or second line, such as rulings, `Resets:`, `Evidence:` and verdict markers, are unaffected by it. Signed comments and older unsigned ones therefore read the same, and a retry finds its earlier comment. The author and the trusted associations are unchanged.
