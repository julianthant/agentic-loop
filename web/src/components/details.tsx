import { ArrowUpRight, Check, X } from 'lucide-react'
import { Fragment, createContext, useContext, type ReactNode } from 'react'
import { featureReadiness, ticketStatus } from '../lib/active.ts'
import { headlineOf, type DecisionNote, type Note } from '../lib/attention.ts'
import { explain, readableTitle } from '../lib/explain.ts'
import { unlisted } from '../lib/present.ts'
import { isFeature, isOpen, type Row } from '../lib/model.ts'
import { STAGES, kindOf, trackLabel, trackOf, waitOf, whoOf, type FeatureState, type Model } from '../lib/roadmap.ts'
import { Mark, Pop, Section, StatusBadge, cn, ticketTone } from './ui.tsx'

const ext = { target: '_blank', rel: 'noopener noreferrer' }
const nowSeconds = () => Date.now() / 1000

export function IssueLink({ row, children, className }: { row: Row; children?: ReactNode; className?: string }) {
  if (!row.html_url) return <span className={className}>{children ?? row.title}</span>
  return <a href={row.html_url} {...ext} className={cn('hover:underline', className)}>{children ?? row.title}</a>
}

const pullUrl = (row: Row) => row.pull_request?.html_url ?? row.pull_request?.url

export const StaleSince = createContext<string | null>(null)

export function StageTrack({ row, hidePr }: { row: Row; hidePr?: boolean }) {
  const track = trackOf(row)
  if (!track) return <span className="text-muted-foreground">Not started</span>
  const pr = row.pull_request
  return (
    <div className="grid justify-items-start gap-2">
      <div className="flex flex-wrap items-center gap-x-2.5 gap-y-2">
        <ol className="flex h-5 items-center" aria-label="Stage">
          {STAGES.map((label, i) => {
            const state = track[i]
            const name = `${label}: ${state === 'active' ? 'in progress' : state === 'failed' ? 'stopped' : state === 'waiting' ? 'waiting for an answer' : state}`
            return (
              <li key={label} className="flex items-center">
                {i > 0 && <span aria-hidden className={cn('h-px w-2', track[i - 1] === 'done' ? 'bg-done/60' : 'bg-border')} />}
                <span role="img" aria-label={name} title={name} className={cn('grid size-3.5 place-items-center rounded-full border-[1.5px] border-faint text-background',
                  state === 'done' && 'border-done bg-done', state === 'active' && 'border-run bg-run',
                  state === 'waiting' && 'border-you bg-you-bg', state === 'failed' && 'border-blk bg-blk')}>
                  {state === 'done' && <Check aria-hidden className="size-2.5" strokeWidth={3} />}
                  {state === 'failed' && <X aria-hidden className="size-2.5" strokeWidth={3} />}
                </span>
              </li>
            )
          })}
        </ol>
        <span aria-hidden className="font-medium whitespace-nowrap">{trackLabel(track)}</span>
      </div>
      {!hidePr && pr && pullUrl(row) && <a href={pullUrl(row)} {...ext} className="whitespace-nowrap text-muted-foreground underline decoration-faint hover:text-foreground hover:decoration-foreground">PR #{pr.number}</a>}
    </div>
  )
}

const TONE: Record<Note['tone'], string> = { you: 'text-foreground', blk: 'text-blk', muted: 'text-muted-foreground' }

export function Notes({ notes, compact }: { notes: Note[]; compact?: boolean }) {
  return notes.map((note, i) => (
    <div key={i} className="grid min-w-0 gap-1 [overflow-wrap:anywhere]">
      <p className={cn(compact ? 'line-clamp-3' : 'text-sm leading-snug', TONE[note.tone], !compact && i === 0 && 'font-medium')}>
        {note.label && <span className="font-medium">{note.label}: </span>}{note.lead}
      </p>
      {!compact && note.full && (
        <details className="min-w-0 text-xs">
          <summary className="w-fit cursor-pointer rounded-md py-1 font-medium text-muted-foreground hover:text-foreground">Full message</summary>
          <p className="mt-1 rounded-md bg-muted p-3 leading-relaxed whitespace-pre-wrap select-text">{note.full}</p>
        </details>
      )}
    </div>
  ))
}

const moreWarnings = (warnings: string[]) => (warnings.length > 1 ? ` · ${warnings.length - 1} more in status` : '')

export function Warnings({ warnings, compact }: { warnings: string[]; compact?: boolean }) {
  if (!warnings.length) return null
  if (compact) return (
    <p className="line-clamp-2 min-w-0 text-muted-foreground [overflow-wrap:anywhere]">
      <span className="font-medium text-foreground">Fleet warning: </span>{warnings[0]}{moreWarnings(warnings)}
    </p>
  )
  return (
    <Section title="Fleet warnings">
      <ul aria-label="Fleet warnings" className="grid min-w-0 gap-1 text-xs text-muted-foreground [overflow-wrap:anywhere]">
        {warnings.map((warning, i) => <li key={i} className="whitespace-pre-wrap">{warning}</li>)}
      </ul>
    </Section>
  )
}

export function Who({ row }: { row: Row }) {
  if (!row.leases.length) return <span className="text-muted-foreground">{(kindOf(row) !== 'wait' && waitOf(row)) || 'No lease'}</span>
  return (
    <ul className="grid min-w-0 gap-4 [overflow-wrap:anywhere]">
      {whoOf(row, nowSeconds()).map((w, k) => (
        <li key={k} title={w.route} className="grid gap-2">
          <span className="font-medium">{w.top}</span>
          <span className="flex flex-wrap text-muted-foreground">
            {w.items.map((item, i) => <span key={i} className={cn(item.warn && 'font-medium text-blk')}>{i > 0 && <span aria-hidden className="px-1.5">·</span>}{item.text}</span>)}
          </span>
        </li>
      ))}
    </ul>
  )
}

function MiniRow({ row, status }: { row: Row; status?: boolean }) {
  const { kind, label } = ticketStatus(row)
  return (
    <li className="flex flex-wrap items-start gap-x-2 py-0.5">
      <Mark kind={kind} className="mt-0.5" />
      <IssueLink row={row} className="min-w-0 flex-1 text-[13px] leading-snug [overflow-wrap:anywhere]"><span className="text-muted-foreground">#{row.number}</span> {readableTitle(row.title)}</IssueLink>
      {status && isOpen(row) && <span className="text-xs text-muted-foreground max-sm:basis-full max-sm:pl-6 sm:shrink-0 sm:whitespace-nowrap">{label}</span>}
    </li>
  )
}

function List({ rows, max = 6, status }: { rows: Row[]; max?: number; status?: boolean }) {
  if (!rows.length) return null
  return <ul>{rows.slice(0, max).map((r) => <MiniRow key={r.html_url ?? r.number} row={r} status={status} />)}{rows.length > max && <li className="text-xs text-muted-foreground">and {rows.length - max} more</li>}</ul>
}

const repoOf = (row: Row) => /github\.com\/([^/]+\/[^/]+)/i.exec(row.html_url ?? '')?.[1].toLowerCase()
const blockerName = (blocker: Row, row: Row) => `${repoOf(blocker) && repoOf(blocker) !== repoOf(row) ? repoOf(blocker) : ''}#${blocker.number}`

export function WaitsOn({ m, row }: { m: Model; row: Row }) {
  const open = m.blockers(row).filter(isOpen)
  if (!open.length) return null
  return (
    <p className="text-muted-foreground [overflow-wrap:anywhere]">Waits on {open.map((blocker, i) => (
      <Fragment key={blocker.html_url ?? blocker.number}>{i > 0 && ', '}<IssueLink row={blocker} className="underline decoration-faint hover:text-foreground hover:decoration-foreground">{blockerName(blocker, row)}</IssueLink> ({ticketStatus(blocker).label})</Fragment>
    ))}</p>
  )
}

function Decisions({ decisions }: { decisions: DecisionNote[] }) {
  return (
    <ul aria-label="Decisions" className="grid gap-2">
      {decisions.map(({ id, lead, recommendation }) => (
        <li key={id} className="grid gap-0.5">
          <p className="line-clamp-3">{lead}</p>
          {recommendation && <p className="line-clamp-2 text-muted-foreground"><span className="font-medium">Recommendation: </span>{recommendation}</p>}
          {id.startsWith('msg_') && <code className="break-all text-xs text-muted-foreground">fleet decisions answer {id}</code>}
        </li>
      ))}
    </ul>
  )
}

function GitHubStatus({ m, row }: { m: Model; row: Row }) {
  const stale = useContext(StaleSince)
  const numbers = row.fleet_ticket?.issues ?? [row.number]
  const blockers = unlisted(row.fleet_ticket?.blockers, m.blockers(row).map((blocker) => blockerName(blocker, row)))
  const pulls = unlisted(row.fleet_ticket?.pulls, row.pull_request && pullUrl(row) ? [`#${row.pull_request.number}`] : [])
  return (
    <Section title="GitHub">
      {stale && <p className="text-xs text-muted-foreground">Last synced {stale}</p>}
      {blockers.length > 0 && <p className="text-[13px] text-blk">Waits on {blockers.join(', ')}</p>}
      {pulls.length > 0 && <p className="text-[13px] text-muted-foreground">Open PR {pulls.join(', ')}</p>}
      {numbers.map(n => {
        const issue = m.sourceBy.get(n)
        if (!issue) return <p key={n}>#{n} · Issue unavailable</p>
        const stage = issue.card?.stage?.name
        const status = [issue.state, issue.card?.status?.name, stage !== 'Needs you' && stage].filter(Boolean)
        return <div key={n} className="flex flex-wrap items-baseline gap-x-2 text-[13px]">
          <IssueLink row={issue} className="font-medium text-muted-foreground">#{n}</IssueLink>
          <span className="capitalize text-muted-foreground">{[...new Set(status)].join(' · ')}</span>
          {numbers.length > 1 && <span className="w-full wrap-anywhere">{readableTitle(issue.title)}</span>}
        </div>
      })}
    </Section>
  )
}

export function Details({ m, row, slice }: { m: Model; row: Row; slice?: FeatureState }) {
  const fs = isFeature(row) ? slice ?? m.featureState(row) : null
  const parent = m.find(row.parent)
  const waits = fs ? fs.waits : m.blockers(row)
  const frees = fs ? fs.frees : m.unblocks.get(row.number) ?? []
  const head = fs ? null : headlineOf(row, m.haltOf(row))
  const status = head && ticketStatus(row, head)
  const tickets = fs ? [...fs.tickets].sort((a, b) => +isOpen(b) - +isOpen(a) || a.number - b.number) : []
  return (
    <>
      <div className="grid gap-1">
        <IssueLink row={row} className="font-semibold leading-snug [overflow-wrap:anywhere]">{readableTitle(row.title)}</IssueLink>
        <p className="text-xs text-muted-foreground">#{row.number}{parent && <> · {readableTitle(parent.title)}</>}{row.milestone && <> · {row.milestone.title}</>}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {fs && <StatusBadge kind={featureReadiness(row, fs.tickets)} />}
        {status && <StatusBadge kind={status.kind} label={status.label} />}
        {status?.detail && <span className="text-xs text-muted-foreground">{status.detail}</span>}
        {fs && <span className="text-xs text-muted-foreground">{row.sub_issues.length ? `${fs.done}/${fs.tickets.length} tickets closed${fs.running ? ` · ${fs.running} in progress` : ''}` : 'Not split into tickets yet'}</span>}
        {head?.counters && <span className="text-xs text-muted-foreground">{head.counters}</span>}
      </div>
      <GitHubStatus m={m} row={row} />
      {row.resolved_wait && <p className="text-[13px] text-muted-foreground">
        Dependency closed · {row.resolved_wait.closed}
        {row.resolved_wait.remaining && <span className="block">Still held · {row.resolved_wait.remaining}</span>}
      </p>}
      {row.fleet_ticket && row.fleet_ticket.reasons.length > 0 && <Section title="Fleet checks">
        {row.fleet_ticket.reasons.map(reason => <p key={reason} className="text-[13px]">{reason}</p>)}
      </Section>}
      {head && <Notes notes={head.notes} />}
      {head && <Warnings warnings={head.warnings} />}
      {!fs && trackOf(row) && <StageTrack row={row} hidePr />}
      {!fs && (row.leases.length > 0 || trackOf(row)) && <Who row={row} />}
      {waits.length > 0 && <Section title={`Waits on ${waits.length}`}><List rows={waits} status /></Section>}
      <Section title={frees.length ? `Blocks ${frees.length}` : 'Blocks nothing directly'}><List rows={frees} status /></Section>
      {tickets.length > 0 && <Section title={`Tickets ${tickets.length}`}><div className="max-h-48 overflow-y-auto"><List rows={tickets} max={50} /></div></Section>}
      <div className="flex flex-wrap gap-4">
        {row.html_url && <a href={row.html_url} {...ext} className="inline-flex items-center gap-1 text-xs font-medium text-foreground underline decoration-faint hover:decoration-foreground">Open on GitHub<ArrowUpRight aria-hidden className="size-3.5" /></a>}
        {row.pull_request && pullUrl(row) && <a href={pullUrl(row)} {...ext} className="inline-flex items-center gap-1 text-xs font-medium text-foreground underline decoration-faint hover:decoration-foreground">PR #{row.pull_request.number}<ArrowUpRight aria-hidden className="size-3.5" /></a>}
      </div>
    </>
  )
}

export function Explanation({ row }: { row: Row }) {
  const stale = useContext(StaleSince)
  const { title, bullets } = explain(row, { stale })
  return (
    <>
      <h3 className="leading-5 font-semibold [overflow-wrap:anywhere]"><IssueLink row={row} className="underline decoration-faint hover:decoration-foreground">{title}</IssueLink></h3>
      <ul className="grid list-disc gap-2 pl-4 leading-5 marker:text-faint">
        {bullets.map((text) => <li key={text} className="[overflow-wrap:anywhere]">{text}</li>)}
      </ul>
    </>
  )
}

export function TicketName({ row, className, children }: { row: Row; className?: string; children?: ReactNode }) {
  const name = readableTitle(row.title)
  return (
    <Pop narrow label={`About #${row.number}`} trigger={
      <button type="button" aria-label={`#${row.number} ${name}, what this ticket is about`}
        className={cn('rounded-sm text-left decoration-faint underline-offset-3 [overflow-wrap:anywhere] hover:underline data-[state=open]:underline', className)}>
        {children ?? name}{row.fleet_ticket && row.fleet_ticket.issues.length > 1 && <span className="ml-1 text-muted-foreground">· {row.fleet_ticket.issues.map(n => `#${n}`).join(' + ')}</span>}
      </button>
    }><Explanation row={row} /></Pop>
  )
}

export function Square({ m, row, wave }: { m: Model; row: Row; wave: number }) {
  const { kind, label } = ticketStatus(row)
  if (kind === 'done') return null
  return (
    <li>
      <Pop label={`Status of #${row.number}`} trigger={
        <button type="button" aria-label={`Status of #${row.number}, ${readableTitle(row.title)}, ${label}, wave ${wave}`}
          className={cn('min-h-8 min-w-16 scroll-my-24 rounded-lg border px-2.5 py-1 text-[13px] font-semibold tabular-nums transition-colors hover:border-current data-[state=open]:ring-2 data-[state=open]:ring-current pointer-coarse:min-h-11 sm:scroll-my-14', ticketTone[kind])}>
          #{row.number}
        </button>
      }><Details m={m} row={row} /></Pop>
    </li>
  )
}

export function Evidence({ m, row, label, className, children }: { m: Model; row: Row; label: string; className?: string; children: ReactNode }) {
  return (
    <Pop label={`Status of #${row.number}`} trigger={
      <button type="button" aria-label={`Status of #${row.number}: ${label}, show evidence`}
        className={cn('inline-flex items-center gap-1.5 rounded-md text-left hover:bg-accent data-[state=open]:bg-accent', className)}>
        {children}
      </button>
    }><Details m={m} row={row} /></Pop>
  )
}

export function TicketButton({ m, row, status, note, decisions, compact }: { m: Model; row: Row; status?: string; note?: string; decisions?: DecisionNote[]; compact?: boolean }) {
  const head = headlineOf(row, m.haltOf(row))
  const { kind, label: statusLabel } = ticketStatus(row, head)
  const asks = !decisions && head.question
  const block = !decisions && !asks && head.notes.find((n) => n.tone === 'blk')
  const second = decisions || compact ? null : asks ? head.notes[0].lead : block ? block.lead : head.fleet
  const label = asks ? '' : note
  const counters = compact ? null : head.counters
  const warnings = compact ? [] : head.warnings
  return (
    <li className="grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-1.5 gap-y-1 px-1.5 py-1.5">
      <Evidence m={m} row={row} label={status || statusLabel} className="-mt-0.5 -ml-1 size-6 justify-center pointer-coarse:size-11">
        <Mark kind={kind} />
      </Evidence>
      <span className="flex min-w-0 items-start gap-1.5 text-[13px] leading-5 pointer-coarse:pt-3"><IssueLink row={row} className="shrink-0 text-muted-foreground">#{row.number}</IssueLink><TicketName row={row} className="min-w-0 font-medium" /></span>
      {(label || decisions || second || counters || warnings.length > 0) && (
        <div className="col-start-2 grid min-w-0 gap-1 text-[13px] leading-5 [overflow-wrap:anywhere]">
          {label && <p className="text-xs text-muted-foreground">{label}</p>}
          {decisions && <Decisions decisions={decisions} />}
          {decisions && <WaitsOn m={m} row={row} />}
          {second && <p className={cn('line-clamp-3', block && 'text-blk')}>{asks && <span className="font-medium text-you">Worker question: </span>}{second}</p>}
          {counters && <p className="text-xs text-muted-foreground">{counters}</p>}
          <Warnings warnings={warnings} compact />
        </div>
      )}
    </li>
  )
}
