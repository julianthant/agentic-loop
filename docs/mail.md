# Mail

The loop's tab owns the Run, so every worker's mail arrives there. Each check the loop reads one
batch and sorts each message by type:

| Mail | Pile | What the loop does |
| --- | --- | --- |
| `question` or `escalation` | forward | Lists it in `/api/decisions` and sends it to the registered orchestrator terminal. |
| `worker_done` with outcome `failed` | forward | The same. |
| A message in the thread of one of the loop's forwards | answer | Replies to the original message with the answer, then removes the item from the list. |
| Anything else | drop | Writes one log line and drops it. |

The list lives in the `decisions` table of the accounts database and is served at
`GET /api/decisions` and as the `decisions` event on the tracking stream. An item leaves when its
answer has been relayed, or when the sender's Dispatch has ended and Orca refuses the reply.
A live coder's question also leaves when its [wait clock](rounds.md) runs out: after `[loop] wait_minutes`
(default 30; 0 turns it off) without an answer, the loop mails the coder to proceed on its own recommendation
and settles the question with the log line `settled: no answer in N minutes; the coder proceeds on its own
recommendation`. A reply that arrives after that is dropped with a log line. A question that names
`operator sign-in`, `operator live run`, `operator production release` or `operator preview`
waits for a person and has no clock.
The same endpoint includes stuck tickets from the loop's latest check. Red CI and FIX round limits
do not appear there while the [failure ladder](failure-ladder.md) is on, and neither does a
hard-tier after-advice flag; the ladder asks for advice, promotes or ends the ticket itself. With
`failure_ladder = false`, post a trusted `Ruling:` comment on the issue with exactly
`Resets: FIX count` on line two to clear a FIX decision and restart its count. The next three FIX
verdicts on that tier open a new decision and send a new notification.
For no-commit flags, and after-advice flags with the ladder off, a trusted `Ruling:`, a coder escalation or a new pushed commit
still resets the flag.

From an existing orchestrator session, run `fleet handoff --register-orchestrator` once.
`fleet handoff --orchestrator --file <handoff>` registers the successor before closing the old
tab. Mail follows the registered handle when the tab is renamed. When the registration is
missing or the terminal is gone, `GET /api/loop` reports `no orchestrator registered` in
`orchestrator_status`. The loop logs each waiting item once and keeps it for the next registered
session. After ten minutes without a forward, the existing question entry names the asker.

When the checkout is behind and hits the same pull blocker twice in a row, the loop forwards one pull
decision for the project to the orchestrator. The loop ignores replies to that item and clears it after
a successful pull. If a fetch fails, the loop uses the last fetched base ref to tell whether the local
base is behind.

## Findings

`fleet ask --findings <text>` sends an [investigation's](tickets.md#investigations-and-follow-ups) findings through the
same question path. The Orca request is derived from the ticket and its latest trusted `Ruling:`, so a retry or a
restarted coder cannot raise a second question before the next ruling. Orca refuses reworded findings for the same
request, and the command then prints `"sent": false` and exits 0. The command reads the issue first and sends nothing
when tracking has no fresh copy. An answer does not authorize edits. Only a grant on the issue does.

## Live check (2026-12-05)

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
  already handed back is settled and not forwarded. The same notice is still forwarded while the
  round is coding.
