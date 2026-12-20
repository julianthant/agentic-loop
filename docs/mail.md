# Mail

The loop's tab owns the Run, so every worker's mail arrives there. The loop sends no mail to an
orchestrator and waits for none: the operator reads the Needs a decision list on the roadmap page
(`GET /api/decisions` and the `decisions` event on the tracking stream). Each check the loop reads one
batch and sorts each message by type:

| Mail | Pile | What the loop does |
| --- | --- | --- |
| `question` or `escalation` | listed | Lists it as a `question` with its text. |
| `worker_done` with outcome `failed` | listed | Lists it as a `failed report` notice. |
| `escalation` titled `Worker stopped without reporting` | listed | Settles it if the round was already handed back, otherwise holds it as an `idle stop` notice. |
| A message in the thread of a forward made before this change | answer | Relays it as an answer, as below. |
| Anything else | drop | Writes one log line and drops it. |

## Answering a question

The operator, or an assistant session acting for them, answers a listed question with

```sh
fleet decisions answer <message-id> --text "<answer>"
```

The command stores the answer and prints `{"answered": "<message-id>", "state": "answered"}`. Repeating it keeps
the first answer and prints `"state": "answered already"`. It refuses an unknown ID, an item that is not a worker
question, and a coder or reviewer session. On its next check the loop replies to the worker's original message
with the answer, records the delivery on the lease and removes the item. If the worker's Dispatch has ended, the
answer is saved for the replacement session. A trusted `Ruling:` comment on the issue still wakes a coder that
recorded `Waiting on: operator` (see [rounds](rounds.md)).

A live coder's question also leaves the list when its [wait clock](rounds.md) runs out: after `[loop] wait_minutes`
(default 30; 0 turns it off) without an answer, the loop mails the coder to proceed on its own recommendation
and settles the question with the log line `settled: no answer in N minutes; the coder proceeds on its own
recommendation`. The question has then left the list, so `fleet decisions answer` refuses it; send a later ruling as a `Ruling:` comment. A question that names `operator sign-in`,
`operator live run`, `operator production release` or `operator preview` waits for a person, has no clock, and
stays listed until the operator answers it.

Failed reports and stop notices are notices: nothing waits for a reply, and the loop's restart rules handle the
worker. Each check settles, with a logged reason, a question or notice whose ticket is closed or whose asker has
no live lease, and a held stop notice whose worker records a purposeful `Waiting on:` step.

`fleet decisions settle <message-id> --reason <text>` dismisses any item that is not a worker question.

## Decision kinds

Nothing on the list waits for an orchestrator. An item whose ticket has closed is settled at the next check, whether or
not it was ever forwarded. The exception is a `stuck` item the loop raises about a closed ticket, such as a pull request
still open, a merge on another head or a failed cleanup: it stays until that problem clears. An open question also shows
under **Needs action** on its ticket in the roadmap page, with its text and message ID.

| Kind | Raised when | What happens now |
| --- | --- | --- |
| `question` | A worker asks or escalates | Listed for the operator. `fleet decisions answer` relays the answer; the wait clock settles it unless it names a person-only case. Settled when the ticket closes or the asker is gone. |
| `failed report` | A worker reports `failed` | Listed as a notice. Restart rules handle the worker. Settled when the ticket closes or the worker's lease ends. |
| `stop` / `idle stop` | Orca reports `Worker stopped without reporting` | Settled at once for a handed-back round, otherwise held as an `idle stop` notice. Restart rules handle the worker. Settled when the ticket closes, the lease ends, or the worker records a purposeful wait. |
| `stop rate` | A forward-rate marker from before this change | Settled with its worker. New ones are not raised. |
| `stuck` | A loop check flags a ticket (conditions below) | Listed while the condition holds; the loop removes it when the condition clears. |
| `custody` | A custody hold outlives its limit | Listed for the operator; removed when the hold ends. Settled when the ticket closes. |
| `replacement` | A coder replacement is uncertain or has no seat | Listed for the operator; removed once no coder lease of its project matches it. Flagged `coder-replacement` while one does. Settled when the ticket closes. |
| `worktree` | A ticket's worktree drifted from its branch | Listed for the operator; removed when the drift clears. Settled when the ticket closes. |
| `no first turn` / `blocked` | A started session never took a first turn or stopped at a startup prompt | Listed for the operator, who checks the session by hand. Settled when the ticket closes. |
| `pull` | The main checkout is behind and the same pull blocker appears twice | Listed for the operator; removed after a successful pull. |
| `full suite not run` | The newest full-suite runs were all `not run` | Listed for the operator; replaced by a new reason and removed by a pass or fail. |
| `full suite breaker` | A full-suite run is refused at admission | Listed with the newest trip and a count of older ones; removed once a later run is admitted. |

The `stuck` conditions, each listed while it holds and removed by the check that no longer sees it:

| Condition | Meaning | Resolution |
| --- | --- | --- |
| `fix`, `fix-round` | Three FIX verdicts on one tier | With the [failure ladder](failure-ladder.md) on, a loop-routed `fix-round` is not listed: the ladder acts. Otherwise operator: a trusted `Ruling:` with `Resets: FIX count` clears it. |
| `after-advice` | A hard ticket stays red after advice | With the ladder on, not listed: the ladder ends the ticket. Otherwise operator: a trusted `Ruling:`, an escalation or a new commit clears it. |
| `no-commit` | No commit, progress note or card change after a prompt | Mechanical: progress clears it. |
| `restart-mail` | A restart was skipped because mail could not be confirmed | Mechanical: clears when mail is confirmed. |
| `idle-round`, `ci-round`, `landing-round`, `landing-gate`, `review` | A round has not moved, records a blocker such as a cancelled landing CI run, or lacks the route or gate it needs | Operator, unless the round moves. |
| `landing` | Landing cannot advance: a changed head, a conflict, missing admission evidence, a batch stage or a held landing slot | Operator, unless landing advances. |
| `review-start` | A replacement reviewer waits for proof that the old one exited or its launch happened | Operator, unless the proof arrives. |
| `launch-hold`, `unprovable-pane`, `branch-allocation` | A start cannot be proven, or Orca allocated a branch other than the ticket's (a resume start links its open pull request so Orca keeps the name) | Operator, unless the start settles. |
| `custody:<resource>` | A custody queue holds the ticket too long | Operator, unless the hold ends. |
| `resume hold`, `stale-wait` | A dependency wait outlived its blocker | Mechanical: the next resume or a new step clears it. |
| `cleanup` | A closed ticket's cleanup failed | Mechanical: the loop retries the cleanup. |
| `coder-replacement` | Mirrors a `replacement` item | As `replacement`. |
| `model_drift:<role>` | A live coder or reviewer runs a model other than its route and re-seating cannot fix it: no other account of that agent on the session's host serves the model, the reviewer limit for the head is reached, or the account serves the model in another session. The reason names which | Operator, unless the session ends or a seat frees. |
| `worktree_drift` | Mirrors a `worktree` item | As `worktree`. |

The same endpoint includes stuck tickets from the loop's latest check. While the
[failure ladder](failure-ladder.md) is on (the default), a round at its red CI or FIX limit is not
listed as `ci-round` or `fix-round`, and an `after-advice` flag is not listed: the ladder asks for
advice, moves the ticket to the hard tier or ends it. A ticket the ladder ends is listed for the
operator by its `Failed:` issue comment, its `failed` label and the roadmap's Failed status, not as a
decision item. With `failure_ladder = false`, post a trusted `Ruling:` comment on the issue with exactly
`Resets: FIX count` on line two to clear a FIX decision and restart its count. The next three FIX
verdicts on that tier open a new decision.

## The operator's assistant

`fleet handoff --register-orchestrator` and `fleet handoff --orchestrator --file <handoff>` still record and hand
off the operator's assistant session, but nothing in Fleet reads the registration: the loop, the tracking service
and `GET /api/loop` behave the same with or without one. The tracking service wakes no session. Red staging or
production CI and a failed loop start appear in `GET /api/health` as `Release CI` and `Loop start`; full-suite
breaker trips and not-run streaks appear on the decision list.

## Findings

`fleet ask --findings <text>` sends an [investigation's](tickets.md#investigations-and-follow-ups) findings through the
same question path. The Orca request is derived from the ticket and its latest trusted `Ruling:`, so a retry or a
restarted coder cannot raise a second question before the next ruling. Orca refuses reworded findings for the same
request, and the command then prints `"sent": false` and exits 0. The command reads the issue first and sends nothing
when tracking has no fresh copy. An answer does not authorize edits. Only a grant on the issue does.

## Live check (2026-12-05)

This check proved the relay path the loop still uses for answers; the forward to an orchestrator tab is gone.

Question: when the loop's tab owns the Run and re-sends a worker's question to the orchestrator's
tab, does the orchestrator's reply reach the worker?

Result: **no**. The reply returns to the loop's Run mailbox as a `status` message whose
`thread_id` is the forwarded message's id. A reply from the loop to the original question id does
reach the worker. So the loop relays every answer.

Setup: three tabs on one Orca: a loop tab, a worker started from it, and an orchestrator tab.

```sh
# In the loop tab: own a Run and start a worker that asks one question.
orca orchestration run-create --objective "mail relay live check" --json
orca orchestration worker-start --agent claude --model claude-haiku-5-5 --effort low \
  --worktree current --spec-file spec.txt --json
# The spec says: run `orca orchestration ask --question "mail-check: reply with the word KIWI"`,
# write the answer you receive to a file, then send worker_done.

# In the loop tab: the question arrives in the Run's mailbox.
orca orchestration check --peek --json --full
# -> {"type": "question", "from_handle": "dispatch:<worker>", "to_handle": "run:<run>", ...}

# In the loop tab: re-send it to the orchestrator's tab.
orca orchestration send --to <orchestrator terminal> --type question \
  --subject "Question from <worker>" --body "<question>" --json

# In the orchestrator tab: read it and reply.
orca orchestration check --json
orca orchestration reply --id <forwarded message id> --body KIWI --json

# In the loop tab: the reply is here, not with the worker.
orca orchestration check --peek --json --full
# -> {"type": "status", "from_handle": "<orchestrator terminal>", "to_handle": "run:<run>",
#     "thread_id": "<forwarded message id>", "body": "KIWI"}

# In the loop tab: relay it; the worker wrote KIWI to its file and reported.
orca orchestration reply --id <original question id> --body KIWI --json
```

The same path then ran through `fleet.loop.mail.check_mail` against the real Orca, polling every
five seconds in the loop tab: the question was listed and forwarded, the orchestrator's reply was
relayed, the worker received the answer, and the list was empty again.

## Other Orca facts found on the way

- Orca auto-answers a worker's question with "Your coordinator stopped without answering your
  question … If an answer comes later, it still reaches you" when the coordinator's tab runs no
  agent, as the loop's tab does. A worker that keeps waiting gets the relayed answer later; a
  worker that acts on the auto-answer may finish first. If the threaded reply fails with
  `dispatch_inactive` or `consumer_fenced`, the loop logs it and saves the answer for the
  replacement session.
- When a leased send returns `consumer_fenced`, Fleet reads the lease again and retries once
  if the dispatch or terminal changed. If the late answer still cannot be sent, it stays saved
  for the replacement.
- `--retry-request` takes only a UUID. A UUID chosen by the client is accepted on first use and
  replays the first request on repeats, so the loop derives one from a stable key
  (`uuid5` of `fleet:mail:forward:<message id>:<orchestrator terminal>` or
  `fleet:mail:relay:<message id>`). A key used once with different input is refused with
  `request_mismatch`.
- Orca accepts `--type escalation` only from a Dispatch, so a failed report is forwarded as a
  `question`.
- `orca terminal list` reports each terminal's own title, which its program may overwrite. Tab
  titles are read from `--include-visual-layouts`.
- Orca also mails the Run "Worker stopped without reporting" escalations. A notice for a round
  already handed back is settled. The same notice is held as a notice while the round is coding.
