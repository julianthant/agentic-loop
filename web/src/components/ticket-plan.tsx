import { ChevronDown, GitBranch, GitPullRequest, Tag, X } from 'lucide-react'
import { Dialog } from 'radix-ui'
import { useMemo } from 'react'
import type { Model } from '../lib/roadmap.ts'
import { ticketGroups, type FleetTicket } from '../lib/ticket-plan.ts'
import { headerButton } from '../panels.tsx'
import { IssueLink } from './details.tsx'
import { SelectionControl, ExecutionFeedback } from './execution.tsx'
import { Empty, StatusBadge } from './ui.tsx'

const states = {
  ready: { kind: 'ready', label: 'Ready' },
  active: { kind: 'run', label: 'In progress' },
  blocked: { kind: 'blk', label: 'Blocked' },
  held: { kind: 'held', label: 'Held' },
  check: { kind: 'you', label: 'Check setup' },
} as const

function Ticket({ ticket, m }: { ticket: FleetTicket; m: Model }) {
  return (
    <li className="grid min-w-0 gap-2 px-4 py-3">
      {ticket.batch_label && <p className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <Tag className="size-3.5 shrink-0" aria-hidden /><span className="wrap-anywhere">{ticket.batch_label}</span>
      </p>}
      <p className="text-xs text-muted-foreground">{ticket.issues.filter(number => m.sourceBy.get(number)?.state === 'closed').length} of {ticket.issues.length} sub-issues closed</p>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <ul className="grid min-w-0 flex-1 basis-64 gap-1">
          {ticket.issues.map((number) => {
            const row = m.sourceBy.get(number)
            return <li key={number} className="flex items-baseline gap-2">
              <a href={`https://github.com/${m.repository}/issues/${number}`} className="shrink-0 text-run">#{number}</a>
              <span className="wrap-anywhere font-medium">{row?.title ?? `Sub-issue #${number}`}</span>
            </li>
          })}
        </ul>
        <div className="grid justify-items-end gap-1"><StatusBadge {...states[ticket.status]} />{!ticket.selected && ticket.status !== 'active' && <span className="text-xs text-muted-foreground">Backlog · not activated</span>}</div>
      </div>
      {ticket.blockers.length > 0 && <p className="text-[13px] text-blk">Blocked by {ticket.blockers.join(', ')}</p>}
      {ticket.reasons.map((reason) => <p key={reason} className="text-[13px] text-you">{reason}</p>)}
      {ticket.pulls.length > 0 && <p className="flex items-center gap-1.5 text-[13px] text-run">
        <GitPullRequest className="size-4" aria-hidden />Open PR {ticket.pulls.join(', ')}
      </p>}
      <SelectionControl scope="ticket" number={ticket.issues[0]} label={`ticket #${ticket.issues[0]}`} selected={ticket.selected} />
      <details className="group min-w-0">
        <summary className="flex w-fit max-w-full cursor-pointer items-center gap-1.5 rounded-sm py-1 text-[13px] text-muted-foreground hover:text-foreground">
          <GitBranch className="size-4 shrink-0" aria-hidden />
          <code className="wrap-anywhere">{ticket.branch}</code>
          <ChevronDown aria-hidden className="size-4 shrink-0 group-open:rotate-180" />
          <span className="sr-only">Branch, commits and pull request</span>
        </summary>
        <dl className="mt-2 grid min-w-0 gap-1 rounded-lg bg-background p-3 text-[13px]">
          <dt className="text-muted-foreground">Commits</dt>
          <dd className="font-mono whitespace-pre-wrap wrap-anywhere">{ticket.commits.join('\n')}</dd>
          <dt className="mt-2 text-muted-foreground">PR title</dt>
          <dd className="font-mono wrap-anywhere">{ticket.pr_title}</dd>
          <dt className="mt-2 text-muted-foreground">PR description</dt>
          <dd className="font-mono whitespace-pre-wrap wrap-anywhere">{ticket.pr_body}</dd>
        </dl>
      </details>
    </li>
  )
}

export function TicketPlan({ m, repo }: { m: Model; repo: string }) {
  const { total, issues, groups } = useMemo(() => ticketGroups(m.by), [m.by])
  return (
    <Dialog.Root>
      <Dialog.Trigger className={headerButton}><GitPullRequest className="size-4" aria-hidden />Fleet tickets · {total}</Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/60" />
        <Dialog.Content className="fixed top-1/2 left-1/2 z-50 flex max-h-[94dvh] w-[min(46rem,96vw)] -translate-1/2 flex-col rounded-2xl border bg-card shadow-2xl">
          <header className="flex items-start justify-between gap-2 border-b px-5 py-4">
            <div className="min-w-0">
              <Dialog.Title className="text-lg font-semibold wrap-anywhere">Fleet tickets <span className="text-muted-foreground">· {repo}</span></Dialog.Title>
              <Dialog.Description className="mt-1 text-[13px] text-muted-foreground">
                {issues} open work {issues === 1 ? 'issue' : 'issues'} · {total} {total === 1 ? 'ticket' : 'tickets'} · One PR per ticket.
              </Dialog.Description>
            </div>
            <Dialog.Close aria-label="Close ticket plan" className="rounded-md p-2 hover:bg-accent"><X className="size-4" /></Dialog.Close>
          </header>
          <div className="grid min-h-0 gap-6 overflow-y-auto overscroll-contain p-5">
            <ExecutionFeedback />
            {!total && <Empty>No open work issues in this project.</Empty>}
            {groups.map(({ number, features }) => (
              <section key={number ?? 'missing'} className="grid min-w-0 gap-3">
                <h3 className="font-semibold wrap-anywhere">{number == null ? 'No milestone' :
                  m.milestones.find((v) => v.milestone.number === number)?.milestone.title ?? `Milestone #${number}`}</h3>
                {number != null && <SelectionControl scope="milestone" number={number} label={`milestone #${number}`} />}
                {features.map(({ id, parent, tickets }) => (
                  <section key={id ?? 'missing'} className="min-w-0 rounded-xl border">
                    <h4 className="rounded-t-xl border-b bg-muted px-4 py-3 font-semibold wrap-anywhere">
                      {parent ? <IssueLink row={parent}>#{id} · {parent.title}</IssueLink> : 'Check feature links'}
                    </h4>
                    {id != null && <div className="px-4 py-2"><SelectionControl scope="feature" number={id} label={`feature #${id}`} /></div>}
                    <ul className="divide-y">{tickets.map((ticket) => <Ticket key={ticket.issues.join('-')} m={m} ticket={ticket} />)}</ul>
                  </section>
                ))}
              </section>
            ))}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
