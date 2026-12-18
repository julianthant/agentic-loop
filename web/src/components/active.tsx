import { type ActiveView, type Entry } from '../lib/active.ts'
import { headlineOf } from '../lib/attention.ts'
import { KINDS, KIND_LABEL, type Model } from '../lib/roadmap.ts'
import { TicketButton } from './details.tsx'
import { Empty, Heading, Mark, Pop, Panel } from './ui.tsx'

const attentionNote = (label: string) => (label === 'Needs you' ? '' : label)

function Entries({ m, entries, label, detailed }: { m: Model; entries: Entry[]; label: string; detailed?: boolean }) {
  if (!entries.length) return <Empty>No {label} tickets.</Empty>
  return (
    <ul aria-label={label} className="-mx-1.5 grid">
      {entries.map((e) => detailed
        ? <TicketButton key={e.row.number} m={m} row={e.row} note={attentionNote(headlineOf(e.row).label)} decisions={e.decisions} />
        : <TicketButton key={e.row.number} m={m} row={e.row} note={e.reason} />)}
    </ul>
  )
}

export function StatusStrip({ m, view }: { m: Model; view: ActiveView }) {
  const shown = KINDS.filter((kind) => view.counts[kind].length > 0)
  if (!shown.length) return <p className="text-[13px] text-muted-foreground">No open tickets</p>
  return (
    <ul aria-label="Counts" className="flex flex-wrap items-center gap-x-4 text-[13px] leading-5 text-muted-foreground tabular-nums">
      {KINDS.map((kind) => view.counts[kind].length > 0 && (
        <li key={kind}>
          <Pop label={KIND_LABEL[kind]} trigger={
            <button type="button" className="inline-flex min-h-8 items-center gap-1.5 rounded-md px-1 transition-colors hover:bg-accent/50 hover:text-foreground data-[state=open]:bg-accent pointer-coarse:min-h-11">
              <Mark kind={kind} className="size-3.5" /><b className="font-semibold text-foreground">{view.counts[kind].length}</b>{KIND_LABEL[kind].toLowerCase()}
            </button>
          }>
            <Heading sub>{KIND_LABEL[kind]} · {view.counts[kind].length}</Heading>
            <Entries m={m} entries={view.counts[kind]} label={KIND_LABEL[kind]} />
          </Pop>
        </li>
      ))}
    </ul>
  )
}

export function NeedsYou({ m, view }: { m: Model; view: ActiveView }) {
  if (!view.needsYou.length) return null
  return (
    <Panel sub id="h-you" title="Needs you">
      <Entries m={m} entries={view.needsYou} label="Needs you" detailed />
    </Panel>
  )
}
