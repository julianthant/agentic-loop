# Publish a ticket

Save one example as `brief.md` and run
`fleet ticket --project owner/repo --body-file brief.md --type Task`.
Choose `Feature`, `Task` (default) or `Bug`. Replace the milestone, tier and issue numbers with
open work in the target project. Use `owner/repo#12` for a link in another repository.

Write each field once at the start of a line. Give one to three summary bullets.
Use `Acceptance:` for completion criteria. For work, name the interface each item checks.
Use `Gate: none` or name the proof needed before landing. The coder clears it with a trusted comment whose first line is `Evidence: <gate>` and that names the landing head. Name a gate from `[tickets] person_gates` (default `operator preview`, `live dry run`) only when a person must clear it with a `Ruling:`.

`fleet ticket` refuses, before any write, a `Tier:` that is not a configured tier, the `top` tier, a `Kind:` other
than `backend` or `ui`, and `Kind: ui` on a tier with no Claude route; each refusal names the values it accepts.
A Task or Bug it publishes into a running project is selected and started by the loop without a further step.

## Feature

A Feature groups work. Fleet gives it a milestone and card without assigning a worker or setting Todo.

```text
# Downloadable reports
Summary:
- Let readers keep a copy of a report.
Outcome: Readers can save a complete report.
Milestone: First cut
Acceptance:
- The downloaded rows match the selected report.
```

## Task

```text
# reports / save: Download a report
Summary:
- Readers can download the current table.
Outcome: The download preserves the selected rows.
Stop when: Push the change and hand it back to Fleet.
Owned paths: src/reports/, tests/reports/
Do not touch: Permissions
Branch: task/reports/save
Checks: Task CI runs the download tests.
Skills: tdd
Tier: normal
Kind: backend
Gate: none
Milestone: First cut
Parent: #10
Blocked by: none
Acceptance:
- [ ] Download contains all selected rows. (seam: download API)
```

## Bug

```text
# reports / download: Keep the final row
Summary:
- Include the last row in report downloads.
Observed: A two-row report downloads as one row.
Expected: Both rows appear.
Reproduction: Download the two-row sample and count the data lines.
Outcome: Readers receive every row.
Stop when: Push the fix and hand it back to Fleet.
Owned paths: src/reports/, tests/reports/
Do not touch: Report filters
Branch: task/reports/final-row
Checks: Task CI runs the two-row regression.
Skills: none
Tier: normal
Kind: backend
Gate: none
Milestone: First cut
Parent: #10
Blocked by: #11
Acceptance:
- [ ] Both sample rows appear in order. (seam: download API)
```

## Approved standalone work

Only for an approved one-off, replace the parent line in a Task or Bug with these two lines.
Keep the blocker declaration. Publication requires repository write access and a trusted issue author.

```text
Parent: none
Standalone: approved - remove a retired fixture that belongs to no Feature
```

## Resume an interrupted publication

Keep the original file and type. Repeat the command with `--issue 41`, using the number from
the failure report. Fleet adds missing links, routing labels and card information. It checks
the native links, labels and milestone before queuing work and reads back the card afterward.
If the issue was edited, reparented, archived or started, inspect the conflict before retrying.
Repeating the command without the number creates a new issue.

If a blocker closes before the retry, Fleet refuses the closed reference. Check the existing
issue and its native dependencies with the operator. Have the operator complete the remaining
publication steps on that issue in GitHub. Editing only the local file will fail the body check.
