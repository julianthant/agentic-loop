import { useState } from 'react'
import { BUCKETS, type ActiveView, type Bucket, type Entry } from '../lib/active.ts'
import { headlineOf } from '../lib/attention.ts'
import type { Model } from '../lib/roadmap.ts'
import { TicketButton } from './details.tsx'
import { Empty, Panel, cn } from './ui.tsx'

const attentionNote = (label: string) => (label === 'Needs you' ? '' : label)

function Entries({ m, entries, label, detailed }: { m: Model; entries: Entry[]; label: string; detailed?: boolean }) {
  if (!entries.length) return <Empty>No {label} tickets.</Empty>
  return (
    <ul aria-label={label} className="-mx-1.5 grid">
      {entries.map((e) => detailed
        ? <TicketButton key={e.row.number} m={m} row={e.row} note={attentionNote(headlineOf(e.row).label)} lead={e.reason} />
        : <TicketButton key={e.row.number} m={m} row={e.row} note={e.reason} />)}
    </ul>
  )
}

export function StatusStrip({ m, view }: { m: Model; view: ActiveView }) {
  const [open, setOpen] = useState<Bucket | null>(null)
  const item = 'inline-flex min-h-8 items-center gap-1.5 pointer-coarse:min-h-11'
  return (
    <div className="grid gap-3">
      <ul aria-label="Counts" className="flex flex-wrap items-center gap-x-5 text-[13px] leading-5 text-muted-foreground tabular-nums">
        <li className={item}><span aria-hidden className="size-2 rounded-full bg-run" /><b className="font-semibold text-foreground">{view.active}</b>active</li>
        {BUCKETS.map((bucket) => (
          <li key={bucket}>
            <button type="button" aria-expanded={open === bucket} aria-controls="status-list" onClick={() => setOpen(open === bucket ? null : bucket)}
              className={cn(item, 'border-y-2 border-transparent transition-colors hover:text-foreground', open === bucket && 'border-b-foreground text-foreground')}>
              <b className="font-semibold text-foreground">{view.counts[bucket].length}</b>{bucket.toLowerCase()}
            </button>
          </li>
        ))}
      </ul>
      {open && (
        <section id="status-list" aria-label={open} className="rounded-xl border bg-card p-4">
          <h2 className="mb-2 text-sm font-semibold">{open} · {view.counts[open].length}</h2>
          <Entries m={m} entries={view.counts[open]} label={open} />
        </section>
      )}
    </div>
  )
}

export function NeedsYou({ m, view }: { m: Model; view: ActiveView }) {
  if (!view.needsYou.length) return null
  return (
    <Panel sub id="h-you" title="Needs action" meta="Worker questions and tickets waiting on the operator">
      <Entries m={m} entries={view.needsYou} label="Needs action" detailed />
    </Panel>
  )
}
