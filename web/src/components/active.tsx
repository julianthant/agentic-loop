import { useState } from 'react'
import { BUCKETS, type ActiveView, type Bucket, type Entry } from '../lib/active.ts'
import type { Kind, Model } from '../lib/roadmap.ts'
import { TicketButton } from './details.tsx'
import { Empty, Mark, Panel, cn } from './ui.tsx'

const MARK: Record<Bucket, Kind> = { Todo: 'ready', Blocked: 'blk', Waiting: 'wait', Held: 'held' }

function Entries({ m, entries, label }: { m: Model; entries: Entry[]; label: string }) {
  if (!entries.length) return <Empty>No {label} tickets.</Empty>
  return (
    <ul aria-label={label} className="-mx-1.5 grid">
      {entries.map((e) => <TicketButton key={e.row.number} m={m} row={e.row} note={e.reason} />)}
    </ul>
  )
}

export function StatusStrip({ m, view }: { m: Model; view: ActiveView }) {
  const [open, setOpen] = useState<Bucket | null>(null)
  return (
    <div className="grid gap-3">
      <ul aria-label="Counts" className="grid grid-cols-2 rounded-xl border bg-card sm:flex sm:flex-wrap sm:divide-x">
        <li className="flex items-center gap-2 px-4 py-2.5">
          <Mark kind="run" /><b className="text-lg font-bold tabular-nums">{view.active}</b><span className="text-[13px] text-muted-foreground">active</span>
        </li>
        {BUCKETS.map((bucket) => (
          <li key={bucket}>
            <button type="button" aria-expanded={open === bucket} aria-controls="status-list" onClick={() => setOpen(open === bucket ? null : bucket)}
              className={cn('flex w-full items-center gap-2 px-4 py-2.5 transition-colors hover:bg-accent/50', open === bucket && 'bg-accent')}>
              <Mark kind={MARK[bucket]} /><b className="text-lg font-bold tabular-nums">{view.counts[bucket].length}</b>
              <span className="text-[13px] text-muted-foreground">{bucket.toLowerCase()}</span>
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
    <Panel id="h-you" title="Needs you" meta="Tickets waiting on the operator and open decisions">
      <Entries m={m} entries={view.needsYou} label="Needs you" />
    </Panel>
  )
}
