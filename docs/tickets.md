# Ticket briefs and the audit

`fleet ticket --audit [--project <owner/name or name>]` prints one JSON report of a tracked project's
tickets. The project defaults to the current checkout. The command makes two tracking reads, the project
list and the issue list, and changes nothing. Findings do not change the exit code, and nothing in
publishing, admission or dispatch reads them. Exit 1 means the report could not be made.

## Fleet ticket preview

Open **Fleet tickets** in the Roadmap section. The preview groups open work by milestone and feature. Expand a branch to see suggested commit messages, a PR title and a description. Opening the preview makes no assignments or GitHub changes. When Fleet is running, the scheduler uses the plan for labelled groups and for native sub-issues without an explicit legacy branch.

1. Put a feature in an open GitHub milestone. Give its issues short titles such as `[Auth] Add email verification`.
2. Add each piece of work as a native sub-issue. A child can inherit the feature’s milestone. Give each child a project card and the Task or Bug type. A conflicting milestone needs correction. A Task or Bug with no parent or children can instead run as a standalone ticket.
3. Leave a sub-issue unlabelled for one ticket and one PR. To combine siblings, give each the same GitHub label, such as `fleet:batch:email-verification`. Use a short kebab-case name after `fleet:batch:`. The same label on another feature, milestone or repository creates a separate group. Before work starts, removing a label returns the issue to its own ticket on the next tracking update.
4. Use GitHub’s blocked-by relationship for dependencies. An open blocker on a feature or any member holds the whole ticket. A blocker between two members still counts. Split them if the first needs to merge before the second can start.

### Naming

For sub-issue #11, the preview suggests a branch like `feat/11-add-verified-at-column`. For #11, #12 and #13 under #10, the shared label above gives `feat/10-11-12-13-email-verification`. Branches list child numbers in ascending order. A group with one remaining open child uses the single-issue form.

Commit messages use the child’s scope, title and number. PR titles use the feature for a group and the child for a single ticket. A Bug defaults to `fix` and other work defaults to `feat`. A single change-type label can specify `feat`, `fix`, `test`, `refactor` or `chore`. Each child gets its own closing line in the PR description. The feature stays open.

### Reading the plan

Each open ticket has one Roadmap status. **Blocked** means an open dependency or a recorded block prevents work. **Held** covers other waits, setup checks and work already underway. **Available** means the ticket has no known hold or blocker. Activation, worker capacity and dispatch checks still apply.

A standalone ticket gets its own feature row named from its GitHub title. Fleet uses the issue number for one branch and one PR. An unread parent link, a broken link or a batch label without a shared parent prevents dispatch. Select the issue number to see blockers, hold notes and setup checks. Live questions and gates also appear under **Needs you**.

**Tracking only** lists open features, untyped parents and coordination records. These entries have GitHub issue numbers but no separate worker or PR. Selecting a feature activates its current work tickets.

Fleet clears a dependency wait locally when fresh GitHub links confirm every blocker is closed and the card names a matching dependency. The original board status stays visible under GitHub. A separate instruction on the card keeps the ticket held. Reopening a dependency blocks work again.

### Running a project

A new project starts paused with no tickets selected. In **Fleet tickets**, choose **Activate** for a ticket, feature or milestone. A feature or milestone selects its current tickets. **Hold** removes a selection. These controls save locally and leave GitHub unchanged.

While a project is running, the loop selects each Task or Bug it sees for the first time once that ticket's contract audit is clear and its plan is ready or blocked, at priority 0, so it queues after every prioritized ticket. A new child of a selected group joins that group's selection and keeps its priority. A ticket labelled `later` or `held`, or whose plan or contract needs checking, is not seen until it qualifies. Paused and stopped projects and Roadmap-only mode select nothing automatically; a ticket created while a project is paused is selected once it runs. A ticket already seen keeps the operator's choice, including a group that changed for another reason. The loop's first check after this release records the open tickets without selecting them. Set `auto_select = false` under `[tickets]` in `fleet.toml` to turn this off; the loop then records tickets without selecting them, so turning it back on selects only tickets created later.

**Start** admits selected, ready tickets while the global loop is running. Higher priority goes first, from 9 down to 0. Ties favor the ticket with more downstream dependents, then the lower issue number. A queue position does not override dependencies, project limits or account capacity.

**Pause** prevents new starts and lets current work finish. **Stop** asks available coders to save a handoff at a safe point. Open questions and reviews can delay a handoff. Saved work can resume when the project is running, the ticket is selected and capacity is available. Lowering worker or project limits separately prompts you to choose the affected sessions when you save.

### Dispatch and review

The lowest child number identifies the ticket. To start a group manually, activate it in a running project and start that number. Fleet reserves every member together, uses one project slot and keeps one branch, progress file and PR draft under the leader. Review covers every child. After dispatch the project database holds that assignment through restarts, handoffs and cleanup. Restore the original group in GitHub if a label, title or relationship changes during work. A sibling cannot start separately during the assignment.

Use the same tier, kind and gate across a group. Keep read-only investigations separate. If a member declares owned paths, give every member an explicit writable scope. Fleet checks the combined paths. Number acceptance items and rulings consecutively in issue order and post the required evidence on each issue.

Use the suggested scoped commit format and end each non-merge commit subject with its child number. Keep closing keywords out of commits. Write `pr-body.md` with a `Title: ` first line and the project’s required evidence. Fleet reuses the branch’s draft PR, applies the planned title and writes one closing line per child. A conflicting closing reference stops handoff. The usual CI, review and landing gates still apply.

Unlabelled tickets with an explicit `task/` or `feasibility/` branch keep that branch and their existing handoff rules. Before enabling dispatch, check that the project’s workflow and PR checks accept the generated branches and titles. The fields below describe the existing ticket filing and audit commands.

## Canonical fields

Write each label once, at the start of a line, with its value on that line. `Summary:` and `Acceptance:`
stand alone above their lists.

| Field | Value | Used on |
| --- | --- | --- |
| `Summary:` | One to three bullets in plain words | Every record |
| `Outcome:` | The result a person gets | Every record |
| `Milestone:` | The title of the issue's open milestone | Every record |
| `Stop when:` | The event that ends the work | Task, Bug |
| `Owned paths:` | Comma-separated [pathspecs](rounds.md#loop-owned-task-ci), or `none` | Task, Bug |
| `Do not touch:` | Exclusions or `none` | Manual Task, Bug |
| `Observed:` | What happened | Manual Bug |
| `Expected:` | What should happen | Manual Bug |
| `Reproduction:` | Steps or evidence that demonstrate the failure | Manual Bug |
| `Branch:` | A branch under `task/` or `feasibility/` | Task, Bug |
| `Checks:` | The commands or CI that prove the outcome | Task, Bug |
| `Skills:` | Skill names, or `none` | Task, Bug |
| `Tier:` | A configured tier. `top` only advises, so no coder starts on it | Task, Bug |
| `Kind:` | `backend` or `ui`. `ui` needs a tier with a Claude route, and its reviewer loads `ui-review` ([review](rounds.md#loop-routed-review)) | Task, Bug |
| `Gate:` | The proof a round must clear, or `none`. A posted `Evidence: <gate>` comment on the landing head clears it unless `fleet.toml` lists it in `[tickets] person_gates` (default `operator preview`, `live dry run`), which needs a `Ruling:` | Task, Bug |
| `Acceptance:` | One or more completion criteria. Name the seam for work | Feature, Task, Bug |
| `Parent:` | An open Feature (`owner/name#n` or `#n`) or `none` with standalone approval | Manual Task, Bug. Optional on Feature |
| `Blocked by:` | Comma-separated open issues (`owner/name#n` or `#n`) or `none` | Manual Task, Bug. Optional on Feature |
| `Record:` | `coordination`, for an issue that only groups other work | Coordination |
| `Standalone:` | `approved`, then the reason the ticket has no parent | Standalone |

See [manual ticket authoring](ticket-authoring.md) for complete examples and retry instructions.
Publication checks the brief and native links before writing. The audit reports issues in existing records.

## Who reads what

| Reader | Fields |
| --- | --- |
| Operator and roadmap | `Summary:`, `Outcome:`, `Milestone:`, `Parent:` |
| Loop | `Tier:`, `Kind:`, `Branch:`, `Gate:` and GitHub's own milestone, type and blocked-by links |
| Coder | `Outcome:`, `Stop when:`, `Owned paths:`, `Checks:`, `Skills:`, `Acceptance:`, `Gate:` |
| Reviewer | `Outcome:`, `Owned paths:`, `Acceptance:` |

## Example briefs

Use `fleet ticket` for a Task, `--type Bug` for a manual Bug or `--type Feature` for a Feature.
After publishing, `fleet ticket` asks tracking to read the new issue, so the roadmap lists it at the next poll instead of waiting for GitHub's issue list; if tracking is unreachable it says so on stderr and still exits 0.
An approved standalone uses its Task or Bug type. Write Coordination records in GitHub.
A program that files issues uses the Automatic Bug form. The full-suite
runner does not write `Summary:` or `Acceptance:` yet, so the audit reports those fields on its Bugs.

### Task

```text
# reports / save: Save a report as a file
Summary:
- People can keep a copy of any report.

Outcome: A person can download the report they are viewing.
Stop when: The completed scope is pushed and handed back with `fleet done --pushed <sha>`.
Owned paths: src/reports/, `tests/reports/**`
Branch: `task/reports/save`
Checks: Task CI on the pushed SHA.
Milestone: First cut
Parent: #1
Blocked by: #2
Do not touch: Report permissions.

Acceptance:
- [ ] A saved report has the same rows as the page. (seam: report API)

Skills: tdd
Tier: normal
Kind: backend
Gate: none
```

### Standalone

```text
# cleanup / old-reports: Remove expired report files
Summary:
- Expired report files no longer fill the disk.

Outcome: Files older than 30 days are removed every night.
Stop when: The completed scope is pushed and handed back with `fleet done --pushed <sha>`.
Owned paths: src/cleanup/
Do not touch: Retention policy
Branch: `task/cleanup/old-reports`
Checks: Task CI on the pushed SHA.
Milestone: First cut
Parent: none
Standalone: approved - one repair that belongs to no Feature
Blocked by: none

Acceptance:
- [ ] A 31-day-old file is removed and a 29-day-old file stays. (seam: cleanup command)

Skills: none
Tier: normal
Kind: backend
Gate: none
```

### Automatic Bug

```text
# runner-red / report.test: Failing report test
Summary:
- The report test fails on the full suite.

Outcome: The listed test passes on the full suite.
Stop when: The listed test is green on a later full-suite run.
Owned paths: tests/report.test
Branch: `task/runner-red/report-test`
Checks: The project's task CI on the pushed SHA.
Milestone: First cut
Parent: #1
Blocked by: none

Acceptance:
- [ ] The listed test passes without a weaker assertion. (seam: full suite)

Skills: diagnose
Tier: normal
Kind: backend
Gate: none
```

### Feature

```text
# Reports people can keep
Summary:
- People can save and share reports.

Outcome: A person can keep any report outside the product.
Milestone: First cut
Acceptance:
- Readers can download a report and open it outside the product.
```

### Coordination

```text
# Report work across projects
Record: coordination
Summary:
- Track the report work that spans several projects.

Outcome: Every linked report Feature is closed.
Milestone: First cut
```

## Investigations and follow-ups

A ticket is an investigation when its `Owned paths:` value starts with `none` and its `Stop when:` line does not
hand back work. A line hands back work, and keeps the normal route, when a sentence in it opens in one of these ways:

- `Push the completed scope` or `The final coder round pushes the completed scope`
- `Hand the pushed head to Fleet`, or `Hand it back with fleet done --pushed <sha>`
- `The completed scope is pushed`, or `is merged`, `is landed` or `is handed back`

Any other wording stays read-only, also when it mentions a push: `Report why the pushed head failed CI.` or
`Document the failure of fleet done --pushed.`

An investigation's coder edits nothing and pushes nothing. It posts its diagnosis as one issue comment whose first
line is `Evidence: diagnosis`, with the full SHA of the base commit it read. Then it runs `fleet ask --findings`
once with the cause and the smallest fix, as an outcome and exact paths. See [findings mail](mail.md#findings).
The question is listed for the operator, who decides the next step.

### Approve one bounded follow-up

The operator, or the orchestrator acting for them, posts this comment on the investigation. It can come before or
after the diagnosis. The author must be an owner, member or collaborator.

```text
Ruling: approved follow-up for #12
Outcome: The report reader closes its file after an error.
Owned paths: src/reports/reader.py, tests/reports/test_reader.py
```

The comment has exactly these three lines, and the paths are an exact pathspec list. Every fresh and restarted brief then carries the comment word for word, also when `progress.md` is
newer, and the coder makes that fix without asking again. One grant covers one merged fix.

The ticket stays read-only, and the brief says why, when:

- the comment is free text, names another ticket, or has a missing or extra line
- the comment was edited after it was posted. Post a new one, because the newest grant replaces older ones
- a newer trusted `Ruling:` follows it, whatever it says. To keep the grant, post a separate comment after that
  ruling with only `Ruling: follow-up for #12 unchanged.`, or add `Resets: FIX count` or `Resets: CI count` as its
  second line. `Ruling: operator approved <sha>.` alone does not pause a grant
- a path reaches `.github/`, `fleet.toml` or the project's `operator_approval_paths`, or starts with a wildcard
- the ticket has a `Gate:` other than `none`
- a pull request linked to the ticket merged after the grant

A grant never covers security changes, live writes, releases, gates or weaker checks. Fleet cannot recognise these
from a path, so the brief forbids them and the reviewer checks for them. They need their own ticket.

`fleet done --pushed` reads the issue again. It refuses a path outside the grant, even one named in `pr-body.md` or
listed in `tickets.always_allowed`. It also refuses a fix unless the diagnosis was posted, and last edited, before the
first commit. The diagnosis names a base commit, and the approved files must be unchanged from that commit to the one
the fix started on. A base merged after the fix began does not make it stale.

Each commit must also come after a grant that covers every path it changes. A grant never approves a fix that was
already committed, and reverting an unapproved change does not clear it. Earlier grants keep the work done while they
were current.

A newer ruling pauses the grant from when it was posted, and again from when it was edited.
`Ruling: follow-up for #12 unchanged.` resumes the grant from its own posting time, so a commit made during the pause is
refused. A merge counts as a change when it was made, for the paths its resolution changed itself. Files it took
unchanged from the base do not count, and Fleet refuses a merge of more than two commits. The ruling map, evidence, task
CI and review stay required.

Fleet checks a saved brief against the issue before it starts or recovers a coder. If the grant changed, or the ticket
became an implementation ticket, after a launch was sent and its reply was lost, Fleet holds that launch and raises a
decision instead of sending the old grant or starting a second coder. Inspect the terminal, then run `fleet release`.
`fleet handoff` reads the current ticket before it starts the next coder, and refuses a closed one.

### Stop an unresolved investigation

To end the work, answer the question and close the issue. If the answer ends the investigation and the issue is still
open, the coder runs `fleet done --blocked "Investigation complete: <answer>"`, which frees its seat and leaves one
decision. To continue later, post a grant and run `fleet start <n>`.

When the fix belongs elsewhere, publish it with `fleet ticket` and name it in the ruling. This ruling approves no
edits on the investigation, because it is not a grant:

```text
Ruling: the diagnosis is accepted. #15 owns the fix and its regression test. End #12 without a push.
```

## Reading the report

`active` holds open records and `history` holds closed ones. Tracking lists every open issue and up to
100 recently updated ones, so `history` is not complete. Compare `queue`, which counts audit statuses by
card status, with each record's own `queue` status and stage.

- `needs_review` lists open records with at least one conclusive finding.
- `in_use` lists protected records. Do not edit these without checking with their owner.
- `inconclusive` lists open records that relied on a stale or unread input.

A record can be in more than one list. Each entry has these fields, and `/api/issues` returns the same
object as `contract` on list and numbered reads:

| Field | Meaning |
| --- | --- |
| `record` | `task`, `bug`, `feature`, `coordination`, `standalone` or `unclassified` |
| `type` | GitHub's issue type, or `null` |
| `status` | `clear`, `review`, `inconclusive`, or `history` for a closed issue |
| `stale` | Inputs that were stale or unread: `issues`, `issue_details`, `blocked_by`, `parent`, `pulls` or `tiers` |
| `protected` | Why the record is in use: `lease:<role>`, `round:<state>`, `pull request`, `question` or `hold` |
| `summary` | The bullets under `Summary:` |
| `parent` | `issue` as `owner/name#n`, and `status`: `ok`, `none`, `missing`, `closed`, `wrong-type` or `unknown` |
| `blockers` | `active` and `closed` blockers GitHub links, each as `owner/name#n` |
| `findings` | One `field`, `code`, `message`, `scope` (`active` or `history`) and `conclusive` per problem |

Finding codes are `missing`, `empty`, `repeated`, `invalid`, `closed`, `wrong-type`, `unknown`,
`unclassified`, `untrusted` and `drift`. `drift` means the body disagrees with GitHub's parent, blockers,
milestone or labels. Drift on a closed blocker has `history` scope and does not put a record in review.

A parent must be a Feature or a coordination record. Its type comes from the issues tracking already holds,
across every tracked project. A parent outside them is `unknown`, because the audit makes no extra GitHub
read. `Standalone:` counts only when the issue's author is an owner, member or collaborator.

When tracking's copy of a blocker named only in the body is stale, its drift stays active and inconclusive, and
`stale` lists `blocked_by`. When a stale pull request sample disagrees with the issue's pull request link, the
record stays protected and `stale` lists `pulls`.
