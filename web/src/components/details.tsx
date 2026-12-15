import { ArrowUpRight, Check, X } from 'lucide-react'
import type { ReactNode } from 'react'
import { headlineOf, type Note } from '../lib/attention.ts'
import { isOpen, type Row } from '../lib/model.ts'
import { KIND_LABEL, STAGES, isFeature, kindOf, statusOf, trackOf, waitOf, whoOf, type FeatureState, type Model } from '../lib/roadmap.ts'
import { Mark, Pop, Section, StatusBadge, cn } from './ui.tsx'

const ext = { target: '_blank', rel: 'noopener noreferrer' }
const nowSeconds = () => Date.now() / 1000

export function IssueLink({ row, children, className }: { row: Row; children?: ReactNode; className?: string }) {
  if (!row.html_url) return <span className={className}>{children ?? row.title}</span>
  return <a href={row.html_url} {...ext} className={cn('hover:underline', className)}>{children ?? row.title}</a>
}

const pullUrl = (row: Row) => row.pull_request?.html_url ?? row.pull_request?.url

export function StageTrack({ row, compact }: { row: Row; compact?: boolean }) {
  const track = trackOf(row)
  if (!track) return null
  const pr = row.pull_request
  return (
    <ol className="inline-flex items-start" aria-label="Stage">
      {STAGES.map((label, i) => {
        const state = track[i]
        const name = `${label}: ${state === 'active' ? 'in progress' : state === 'failed' ? 'stopped' : state === 'waiting' ? 'waiting for an answer' : state}`
        return (
          <li key={label} className="flex items-start">
            {i > 0 && <span aria-hidden className={cn('mt-[7px] h-px', compact ? 'w-2' : 'w-3', track[i - 1] === 'done' ? 'bg-done/60' : 'bg-border')} />}
            <div className={cn('grid justify-items-center gap-1', compact ? 'w-12' : 'w-14')}>
              <span role="img" aria-label={name} className={cn('grid size-3.5 place-items-center rounded-full border-[1.5px] border-faint text-background',
                state === 'done' && 'border-done bg-done', state === 'active' && 'border-run bg-run ring-3 ring-run-bg',
                state === 'waiting' && 'border-you bg-you-bg',
                state === 'failed' && 'border-blk bg-blk ring-3 ring-blk-bg')}>
                {state === 'done' && <Check aria-hidden className="size-2.5" strokeWidth={3} />}
                {state === 'failed' && <X aria-hidden className="size-2.5" strokeWidth={3} />}
              </span>
              {i === 3 && pr && pullUrl(row)
                ? <a href={pullUrl(row)} {...ext} aria-label={`Merge, PR #${pr.number}`} className="text-xs whitespace-nowrap underline">PR #{pr.number}</a>
                : <span aria-hidden className={cn('text-xs whitespace-nowrap', state === 'pending' ? 'text-muted-foreground' : 'font-semibold')}>{label}</span>}
            </div>
          </li>
        )
      })}
    </ol>
  )
}

const TONE: Record<Note['tone'], string> = { you: 'text-foreground', blk: 'text-blk', muted: 'text-muted-foreground' }

export function Notes({ notes, compact }: { notes: Note[]; compact?: boolean }) {
  return notes.map((note, i) => (
    <div key={i} className="grid min-w-0 gap-1 [overflow-wrap:anywhere]">
      <p className={cn(compact ? 'line-clamp-3 text-xs' : 'text-sm leading-snug', TONE[note.tone], !compact && i === 0 && 'font-medium')}>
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

const moreWarnings = (warnings: string[]) => (warnings.length > 1 ? ` · ${warnings.length - 1} more in details` : '')

export function Warnings({ warnings, compact }: { warnings: string[]; compact?: boolean }) {
  if (!warnings.length) return null
  if (compact) return (
    <p className="line-clamp-2 min-w-0 text-xs text-muted-foreground [overflow-wrap:anywhere]">
      <span className="font-medium text-you">Fleet warning: </span>{warnings[0]}{moreWarnings(warnings)}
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
  if (!row.leases.length) return <span className="text-xs text-muted-foreground">{(kindOf(row) !== 'wait' && waitOf(row)) || 'No lease'}</span>
  return (
    <ul className="grid min-w-0 gap-1.5 text-xs leading-snug [overflow-wrap:anywhere] md:min-w-44">
      {whoOf(row, nowSeconds()).map((w, k) => (
        <li key={k} title={w.route}>
          <span className="block text-foreground">{w.top}</span>
          <span className="flex flex-wrap gap-x-3 text-muted-foreground">
            {w.items.map((item, i) => <span key={i} className={cn(item.warn && 'font-medium text-you')}>{item.text}</span>)}
          </span>
        </li>
      ))}
    </ul>
  )
}

function MiniRow({ row, status }: { row: Row; status?: boolean }) {
  return (
    <li className="flex flex-wrap items-start gap-x-2 py-0.5">
      <Mark kind={isOpen(row) ? kindOf(row) : 'done'} className="mt-0.5" />
      <IssueLink row={row} className="min-w-0 flex-1 text-[13px] leading-snug [overflow-wrap:anywhere]"><span className="text-muted-foreground">#{row.number}</span> {row.title}</IssueLink>
      {status && isOpen(row) && <span className="text-xs text-muted-foreground max-sm:basis-full max-sm:pl-6 sm:shrink-0 sm:whitespace-nowrap">{statusOf(row).label}</span>}
    </li>
  )
}

function List({ rows, max = 6, status }: { rows: Row[]; max?: number; status?: boolean }) {
  if (!rows.length) return null
  return <ul>{rows.slice(0, max).map((r) => <MiniRow key={r.number} row={r} status={status} />)}{rows.length > max && <li className="text-xs text-muted-foreground">and {rows.length - max} more</li>}</ul>
}

export function Details({ m, row, slice }: { m: Model; row: Row; slice?: FeatureState }) {
  const fs = isFeature(row) ? slice ?? m.featureState(row) : null
  const parent = m.find(row.parent)
  const waits = fs ? fs.waits : m.blockers(row)
  const frees = fs ? fs.frees : m.unblocks.get(row.number) ?? []
  const head = fs ? null : headlineOf(row, m.haltOf(row))
  const tickets = fs ? [...fs.tickets].sort((a, b) => +isOpen(b) - +isOpen(a) || a.number - b.number) : []
  return (
    <>
      <div className="grid gap-1">
        <IssueLink row={row} className="font-semibold leading-snug [overflow-wrap:anywhere]">{row.title}</IssueLink>
        <p className="text-xs text-muted-foreground">#{row.number}{parent && <> · {parent.title}</>}{row.milestone && <> · {row.milestone.title}</>}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {fs ? <StatusBadge kind={fs.kind} /> : head && <StatusBadge kind={head.kind} label={head.label} />}
        {fs && <span className="text-xs text-muted-foreground">{row.sub_issues.length ? `${fs.done}/${fs.tickets.length} tickets closed${fs.running ? ` · ${fs.running} in progress` : ''}` : 'Not split into tickets yet'}</span>}
        {head?.counters && <span className="text-xs text-muted-foreground">{head.counters}</span>}
      </div>
      {head?.question && <h4 className="-mb-2 text-xs font-medium text-you">Worker asks</h4>}
      {head && <Notes notes={head.notes} />}
      {head && <Warnings warnings={head.warnings} />}
      {!fs && trackOf(row) && <StageTrack row={row} />}
      {!fs && (row.leases.length > 0 || trackOf(row)) && <Who row={row} />}
      <Section title={waits.length ? `Waits on ${waits.length}` : 'Waits on nothing'}><List rows={waits} status /></Section>
      <Section title={frees.length ? `Blocks ${frees.length}` : 'Blocks nothing directly'}><List rows={frees} status /></Section>
      {tickets.length > 0 && <Section title={`Tickets ${tickets.length}`}><div className="max-h-48 overflow-y-auto"><List rows={tickets} max={50} /></div></Section>}
      <div className="flex flex-wrap gap-4">
        {row.html_url && <a href={row.html_url} {...ext} className="inline-flex items-center gap-1 text-xs font-medium text-foreground underline decoration-faint hover:decoration-foreground">Open on GitHub<ArrowUpRight aria-hidden className="size-3.5" /></a>}
        {row.pull_request && pullUrl(row) && <a href={pullUrl(row)} {...ext} className="inline-flex items-center gap-1 text-xs font-medium text-foreground underline decoration-faint hover:decoration-foreground">PR #{row.pull_request.number}<ArrowUpRight aria-hidden className="size-3.5" /></a>}
      </div>
    </>
  )
}

export function Square({ m, row, wave }: { m: Model; row: Row; wave: number }) {
  const kind = kindOf(row)
  return (
    <Pop trigger={
      <button type="button" aria-label={`#${row.number} ${row.title}, ${KIND_LABEL[kind]}, wave ${wave}`}
        className="inline-flex h-7 items-center gap-1 rounded-md px-1 text-xs tabular-nums text-muted-foreground hover:bg-accent hover:text-foreground data-[state=open]:bg-accent data-[state=open]:text-foreground">
        <Mark kind={kind} /><span aria-hidden>{row.number}</span>
      </button>
    }><Details m={m} row={row} /></Pop>
  )
}

export function TicketButton({ m, row, note, lead }: { m: Model; row: Row; note: string; lead?: string }) {
  const kind = kindOf(row)
  const head = headlineOf(row)
  const block = !lead && head.notes.find((n) => n.tone === 'blk')
  const second = lead ?? (block ? block.lead : null)
  const asks = !!lead && head.question
  const warned = head.warnings.length ? `${head.warnings.length} Fleet warning${head.warnings.length === 1 ? '' : 's'}` : null
  return (
    <li>
      <Pop trigger={
        <button type="button" aria-label={[`#${row.number} ${row.title}`, KIND_LABEL[kind], note, second && `${asks ? 'Worker asks: ' : ''}${second}`, head.counters, warned].filter(Boolean).join(', ')}
          className="grid w-full grid-cols-[16px_minmax(0,1fr)] items-start gap-x-2.5 gap-y-0.5 rounded-md px-1.5 py-1.5 text-left hover:bg-accent/70 data-[state=open]:bg-accent sm:grid-cols-[16px_minmax(0,1fr)_auto] sm:items-center">
          <Mark kind={kind} className="max-sm:mt-0.5" />
          <span className="line-clamp-2 text-[13px] font-medium [overflow-wrap:anywhere] sm:truncate"><span className="font-normal text-muted-foreground">#{row.number}</span> {row.title}</span>
          {note && <span className="col-start-2 text-xs text-muted-foreground [overflow-wrap:anywhere] sm:col-start-auto sm:max-w-[min(40vw,11rem)] sm:truncate">{note}</span>}
          {(second || head.counters || warned) && (
            <span className="col-start-2 col-end-[-1] grid min-w-0 gap-0.5 text-left text-xs [overflow-wrap:anywhere]">
              {second && <span className={cn('line-clamp-2', block && 'text-blk')}>{asks && <span className="font-medium text-you">Worker asks: </span>}{second}</span>}
              {head.counters && <span className="text-muted-foreground">{head.counters}</span>}
              {head.warnings.length > 0 && <span className="line-clamp-1 text-muted-foreground"><span className="font-medium text-you">Fleet warning: </span>{head.warnings[0]}{moreWarnings(head.warnings)}</span>}
            </span>
          )}
        </button>
      }><Details m={m} row={row} /></Pop>
    </li>
  )
}
