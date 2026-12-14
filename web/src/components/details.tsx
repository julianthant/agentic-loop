import { ArrowUpRight, Check, X } from 'lucide-react'
import type { ReactNode } from 'react'
import { isMerged, isOpen, type Row } from '../lib/model.ts'
import { KIND_LABEL, STAGES, isFeature, kindOf, statusOf, trackOf, waitOf, whoOf, type FeatureState, type Model } from '../lib/roadmap.ts'
import { Mark, Pop, Section, StatusBadge, cn, rowButton } from './ui.tsx'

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
        const name = `${label}: ${state === 'active' ? 'in progress' : state === 'failed' ? 'stopped' : state}`
        return (
          <li key={label} className="flex items-start">
            {i > 0 && <span aria-hidden className={cn('mt-[7px] h-px', compact ? 'w-2' : 'w-3', track[i - 1] === 'done' ? 'bg-done/60' : 'bg-border')} />}
            <div className={cn('grid justify-items-center gap-1', compact ? 'w-12' : 'w-14')}>
              <span role="img" aria-label={name} className={cn('grid size-3.5 place-items-center rounded-full border-[1.5px] border-faint text-background',
                state === 'done' && 'border-done bg-done', state === 'active' && 'border-run bg-run ring-3 ring-run-bg',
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

export function RoundNotes({ status }: { status: ReturnType<typeof statusOf> }) {
  const { counters, blocked, step, signal } = status
  return (
    <>
      {signal && <p className="text-xs font-medium text-you [overflow-wrap:anywhere]">{signal}</p>}
      {counters && <p className="text-xs whitespace-nowrap text-muted-foreground">{counters}</p>}
      {blocked && <p className="text-xs text-blk [overflow-wrap:anywhere]">{blocked}</p>}
      {step && <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">{step}</p>}
    </>
  )
}

export function Who({ row }: { row: Row }) {
  if (!row.leases.length) return <span className="text-xs text-muted-foreground">{waitOf(row) ?? 'No lease'}</span>
  return (
    <ul className="grid min-w-44 gap-1.5 text-xs leading-snug">
      {whoOf(row, nowSeconds()).map((w, k) => (
        <li key={k} title={w.route}>
          <span className="block whitespace-nowrap text-foreground">{w.top}</span>
          <span className="flex flex-wrap gap-x-1.5 text-muted-foreground">
            {w.items.map((item, i) => (
              <span key={i} className={`whitespace-nowrap ${w.stale && i === w.ageIndex ? 'text-you' : ''}`}>{item}</span>
            ))}
          </span>
        </li>
      ))}
    </ul>
  )
}

export function Halt({ m, row }: { m: Model; row: Row }) {
  const halt = m.haltOf(row)
  return halt ? <p className="text-xs font-medium text-you">{halt}</p> : null
}

function MiniRow({ row, status }: { row: Row; status?: boolean }) {
  return (
    <li className="flex items-start gap-2 py-0.5">
      <Mark kind={isOpen(row) ? kindOf(row) : 'done'} className="mt-0.5" />
      <IssueLink row={row} className="min-w-0 flex-1 text-[13px] leading-snug"><span className="text-muted-foreground">#{row.number}</span> {row.title}</IssueLink>
      {status && isOpen(row) && <span className="shrink-0 text-xs whitespace-nowrap text-muted-foreground">{statusOf(row).label}</span>}
    </li>
  )
}

function List({ rows, max = 6, status }: { rows: Row[]; max?: number; status?: boolean }) {
  if (!rows.length) return null
  return <ul>{rows.slice(0, max).map((r) => <MiniRow key={r.number} row={r} status={status} />)}{rows.length > max && <li className="text-xs text-muted-foreground">and {rows.length - max} more</li>}</ul>
}

export function Details({ m, row, slice }: { m: Model; row: Row; slice?: FeatureState }) {
  const fs = isFeature(row) ? slice ?? m.featureState(row) : null
  const kind = fs ? fs.kind : isOpen(row) ? kindOf(row) : 'done'
  const parent = m.find(row.parent)
  const waits = fs ? fs.waits : m.blockers(row)
  const frees = fs ? fs.frees : m.unblocks.get(row.number) ?? []
  const status = statusOf(row)
  const tickets = fs ? [...fs.tickets].sort((a, b) => +isOpen(b) - +isOpen(a) || a.number - b.number) : []
  return (
    <>
      <div className="grid gap-1">
        <IssueLink row={row} className="font-semibold leading-snug">{row.title}</IssueLink>
        <p className="text-xs text-muted-foreground">#{row.number}{parent && <> · {parent.title}</>}{row.milestone && <> · {row.milestone.title}</>}</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <StatusBadge kind={kind} />
        {fs && <span className="text-xs text-muted-foreground">{row.sub_issues.length ? `${fs.done}/${fs.tickets.length} tickets closed${fs.running ? ` · ${fs.running} in progress` : ''}` : 'Not split into tickets yet'}</span>}
        {!fs && (row.round || row.card?.stage?.name || isMerged(row) || (kind === 'held' && row.batch)) && <span className="text-xs text-muted-foreground">{status.label}</span>}
      </div>
      {!fs && <RoundNotes status={status} />}
      {!fs && <Halt m={m} row={row} />}
      {!fs && trackOf(row) && <StageTrack row={row} />}
      {!fs && row.leases.length > 0 && <Who row={row} />}
      <Section title={waits.length ? `Waits on ${waits.length}` : 'Waits on nothing'}><List rows={waits} status /></Section>
      <Section title={frees.length ? `Blocks ${frees.length}` : 'Blocks nothing directly'}><List rows={frees} status /></Section>
      {tickets.length > 0 && <Section title={`Tickets ${tickets.length}`}><div className="max-h-48 overflow-y-auto"><List rows={tickets} max={50} /></div></Section>}
      <div className="flex flex-wrap gap-4">
        {row.html_url && <a href={row.html_url} {...ext} className="inline-flex items-center gap-1 text-xs font-medium text-foreground underline decoration-faint hover:decoration-foreground">Open #{row.number} on GitHub<ArrowUpRight aria-hidden className="size-3.5" /></a>}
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

export function TicketButton({ m, row, note, label }: { m: Model; row: Row; note: string; label?: string }) {
  const kind = kindOf(row)
  const status = row.round && isOpen(row) ? statusOf(row) : null
  const round = [status?.counters, status?.blocked].filter(Boolean).join(', ')
  return (
    <li>
      <Pop side="left" trigger={
        <button type="button" aria-label={[`#${row.number} ${row.title}`, KIND_LABEL[kind], note, round].filter(Boolean).join(', ')} className={rowButton}>
          <Mark kind={kind} />
          <span className="truncate text-[13px] font-medium">{label ?? row.title}</span>
          <span className="max-w-[min(40vw,11rem)] truncate text-xs text-muted-foreground">{note}</span>
          {status && <span className="col-start-2 col-end-[-1] grid text-left"><RoundNotes status={{ ...status, step: null }} /></span>}
        </button>
      }><Details m={m} row={row} /></Pop>
    </li>
  )
}
