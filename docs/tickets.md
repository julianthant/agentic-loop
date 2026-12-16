# Ticket briefs and the audit

`fleet ticket --audit [--project <owner/name or name>]` prints one JSON report of a tracked project's
tickets. The project defaults to the current checkout. The command makes two tracking reads, the project
list and the issue list, and changes nothing. Findings do not change the exit code, and nothing in
publishing, admission or dispatch reads them. Exit 1 means the report could not be made.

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
| `Kind:` | `backend` or `ui` | Task, Bug |
| `Gate:` | The proof a round must clear, or `none` | Task, Bug |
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
