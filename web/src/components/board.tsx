import { isOpen, type Row } from '../lib/model.ts'
import { useState, type CSSProperties, type FocusEvent, type ReactNode } from 'react'
import { featureReadiness, ticketStatus } from '../lib/active.ts'
import { headlineOf } from '../lib/attention.ts'
import { readableTitle } from '../lib/explain.ts'
import { KIND_LABEL, type FeatureState, type Model } from '../lib/roadmap.ts'
import { percentClosed, plural } from '../lib/present.ts'
import { Details, Evidence, IssueLink, Notes, Square, StageTrack, TicketButton, TicketName, WaitsOn, Warnings, Who } from './details.tsx'
import { Check, ChevronDown } from 'lucide-react'
import { DropdownMenu as M } from 'radix-ui'
import { Empty, Legend, Mark, Pop, StatusBar, Views, card, cn, rowButton } from './ui.tsx'

function Status({ m, row }: { m: Model; row: Row }) {
  const head = headlineOf(row, m.haltOf(row))
  const { kind, label, detail } = ticketStatus(row, head)
  return (
    <div className="grid min-w-0 gap-2">
      <Evidence m={m} row={row} label={label} className="justify-self-start font-medium"><Mark kind={kind} className="size-3.5" />{label}<ChevronDown aria-hidden className="size-3.5 shrink-0 text-muted-foreground" /></Evidence>
      {detail && <p className="text-muted-foreground">{detail}</p>}
      <Notes notes={head.notes} compact />
      <Chain m={m} row={row} />
      {head.counters && <p className="text-muted-foreground">{head.counters}</p>}
      <Warnings warnings={head.warnings} compact />
    </div>
  )
}

function Chain({ m, row }: { m: Model; row: Row }) {
  const blocks = m.blocksText(row)
  return (
    <>
      <WaitsOn m={m} row={row} />
      {blocks && <p className="[overflow-wrap:anywhere]">{blocks}</p>}
    </>
  )
}

const Title = ({ m, row }: { m: Model; row: Row }) => {
  const place = m.placementOf(row)
  const parent = place ? null : m.find(row.parent)
  return (
    <div className="grid min-w-0 justify-items-start gap-2">
      <IssueLink row={row} className="text-muted-foreground hover:text-foreground">#{row.number}</IssueLink>
      <TicketName row={row} className="font-semibold" />
      {parent && <p className="text-muted-foreground [overflow-wrap:anywhere]">{readableTitle(parent.title)}</p>}
      {place && <p title={place.reason} className="text-muted-foreground [overflow-wrap:anywhere]">{place.title}</p>}
    </div>
  )
}

type Section = { name: string; rows: Row[] }
export function ActiveTable({ m, sections }: { m: Model; sections: Section[] }) {
  return sections.length ? <Active m={m} sections={sections} /> : <div className={card}><Empty>No ticket is active right now.</Empty></div>
}

const COLUMNS: { name: string; width: string; cell: (props: { m: Model; row: Row }) => ReactNode }[] = [
  { name: 'Ticket', width: 'w-[38%]', cell: Title },
  { name: 'Stage', width: 'w-px', cell: StageTrack },
  { name: 'Status', width: 'w-[30%]', cell: Status },
  { name: 'Worker', width: '', cell: Who },
]

function Active({ m, sections }: { m: Model; sections: Section[] }) {
  const head = (s: Section) => <>{s.name} <span className="font-normal text-muted-foreground">· {s.rows.length}</span></>
  const band = 'bg-muted/60 px-5 py-2 text-left font-medium'
  return (
    <div className="min-w-0 overflow-hidden rounded-xl border bg-card text-sm leading-5">
      <div className="lg:hidden">
        {sections.map((s) => (
          <section key={s.name} aria-label={s.name}>
            <h3 className={band}>{head(s)}</h3>
            <ul>{s.rows.map((row) => (
              <li key={row.number} className="grid grid-cols-[minmax(0,1fr)] gap-5 border-b p-5">
                <Title m={m} row={row} />
                <dl className="grid grid-cols-[minmax(0,1fr)] gap-4">
                  {COLUMNS.slice(1).map(({ name, cell: Cell }) => (
                    <div key={name} className="grid gap-x-4 gap-y-1 sm:grid-cols-[5rem_minmax(0,1fr)]"><dt className="text-muted-foreground">{name}</dt><dd className="min-w-0"><Cell m={m} row={row} /></dd></div>
                  ))}
                </dl>
              </li>
            ))}</ul>
          </section>
        ))}
      </div>
      <table className="w-full border-collapse max-lg:hidden">
        <caption className="sr-only">Active tickets by milestone</caption>
        <thead><tr className="border-b text-left text-muted-foreground">
          {COLUMNS.map(({ name, width }) => <th key={name} scope="col" className={cn('px-5 py-3 font-medium', width)}>{name}</th>)}
        </tr></thead>
        {sections.map((s) => (
          <tbody key={s.name} className="border-b last:border-b-0">
            <tr><th scope="rowgroup" colSpan={COLUMNS.length} className={band}>{head(s)}</th></tr>
            {s.rows.map((row) => (
              <tr key={row.number} className="border-b align-top last:border-b-0">
                {COLUMNS.map(({ name, cell: Cell }) => <td key={name} className="p-5"><Cell m={m} row={row} /></td>)}
              </tr>
            ))}
          </tbody>
        ))}
      </table>
    </div>
  )
}

const RING = 8

export function RoadmapGrid({ m }: { m: Model }) {
  return (
    <div className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-5">
      <Waves m={m} />
      <Records title="Coordination" note="Records that organise work and are not counted as tickets" rows={m.coordination}>
        {(row) => (
          <p className="flex min-w-0 items-start gap-1.5 px-1.5 py-1.5 text-[13px] leading-5">
            <IssueLink row={row} className="shrink-0 text-muted-foreground">#{row.number}</IssueLink><TicketName row={row} className="min-w-0 font-medium" />
          </p>
        )}
      </Records>
      <Records title="Features without open tickets" rows={m.idle}>{(row) => <FeatureRow m={m} f={row} s={m.featureState(row)} />}</Records>
    </div>
  )
}

function Records({ title, note, rows, children }: { title: string; note?: string; rows: Row[]; children: (row: Row) => ReactNode }) {
  if (!rows.length) return null
  return (
    <details className="min-w-0 border-t pt-3">
      <summary className="w-fit cursor-pointer rounded-md py-1 text-[13px] font-semibold pointer-coarse:py-3">{title} · {rows.length}</summary>
      {note && <p className="text-xs text-muted-foreground">{note}</p>}
      <ul className="-mx-1.5 mt-1 grid">{rows.map((row) => <li key={row.number}>{children(row)}</li>)}</ul>
    </details>
  )
}

function revealControl({ currentTarget: box, target }: FocusEvent<HTMLElement>) {
  if (!target.matches(':focus-visible')) return
  const [area, control] = [box.getBoundingClientRect(), target.getBoundingClientRect()]
  const covered = target.closest('th') ? 0 : parseFloat(getComputedStyle(box).scrollPaddingLeft) || 0
  const before = control.left - area.left - covered - RING
  const after = control.right - area.right + RING
  if (before < 0) box.scrollLeft += before
  else if (after > 0) box.scrollLeft += Math.min(after, before)
}

function Waves({ m }: { m: Model }) {
  const [showHeld, setShowHeld] = useState(true)
  const [picked, setPicked] = useState<number[]>([])
  if (!m.grid.length) return <Empty>No open tickets to place on the graph.</Empty>
  const known = picked.filter((n) => m.milestones.some((v) => v.milestone.number === n))
  const titles = m.milestones.filter((v) => known.includes(v.milestone.number)).map((v) => v.milestone.title)
  const view = m.graph(known)
  const held = view.rows.filter((r) => r.held).length
  const rows = showHeld ? view.rows : view.rows.filter((r) => !r.held)
  const waves = Array.from({ length: view.maxWave }, (_, k) => k + 1)
  const toggle = (n: number) => setPicked(known.includes(n) ? known.filter((x) => x !== n) : [...known, n])
  const item = 'flex cursor-pointer items-center gap-2.5 rounded-md px-2.5 py-1.5 text-[13px] outline-none data-[highlighted]:bg-accent'
  const box = (on: boolean) => <span aria-hidden className={cn('grid size-4 place-items-center rounded-[4px] border-[1.5px]', on ? 'border-foreground bg-foreground text-background' : 'border-faint')}>{on && <Check className="size-3" strokeWidth={3} />}</span>
  const filter = (
    <M.Root>
      <M.Trigger aria-label="Milestones" className="inline-flex min-w-52 items-center justify-between gap-2 rounded-lg border bg-card px-3 py-1.5 text-[13px] font-medium hover:bg-accent">
        <span className="truncate">{!titles.length ? 'All milestones' : titles.length === 1 ? titles[0] : `${titles.length} milestones`}</span>
        <ChevronDown aria-hidden className="size-4 text-muted-foreground" />
      </M.Trigger>
      <M.Portal>
        <M.Content align="start" sideOffset={6} className="pop z-50 min-w-(--radix-dropdown-menu-trigger-width) rounded-lg border bg-popover p-1 shadow-[0_12px_32px_-8px_rgb(0_0_0/0.6)]">
          <M.CheckboxItem checked={!known.length} onCheckedChange={() => setPicked([])} onSelect={(e) => e.preventDefault()} className={item}>
            {box(!known.length)}All milestones
          </M.CheckboxItem>
          <M.Separator className="my-1 h-px bg-border" />
          {m.milestones.map((v) => (
            <M.CheckboxItem key={v.milestone.number} checked={known.includes(v.milestone.number)} onCheckedChange={() => toggle(v.milestone.number)}
              onSelect={(e) => e.preventDefault()} className={item}>
              {box(known.includes(v.milestone.number))}<span className="flex-1">{v.milestone.title}</span><span className="text-xs text-muted-foreground">{v.open.remaining}</span>
            </M.CheckboxItem>
          ))}
        </M.Content>
      </M.Portal>
    </M.Root>
  )
  const band = (w: number) => (w % 2 ? 'bg-muted/50' : '')
  return (
    <div className="grid min-w-0 content-start gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">{filter}<Legend /></div>
      {!rows.length && <Empty>{titles.length ? `No open tickets in ${titles.join(', ')}.` : 'No open tickets to place on the graph.'}</Empty>}
      <div onFocus={revealControl} className={cn('overflow-x-auto rounded-lg border md:scroll-pl-[260px]', !rows.length && 'hidden')}>
        <table className="w-full min-w-[calc(160px+var(--waves)*104px)] table-fixed border-collapse text-[13px] md:min-w-[calc(260px+var(--waves)*104px)]" style={{ '--waves': waves.length } as CSSProperties}>
          <caption className="sr-only">Open tickets by Feature and wave. A wave is one more than the longest chain of tickets blocking it.</caption>
          <colgroup><col className="w-[260px] max-md:w-[160px]" />{waves.map((w) => <col key={w} />)}</colgroup>
          <thead><tr className="border-b text-left text-xs text-muted-foreground">
            <th scope="col" className="max-md:static sticky left-0 z-10 bg-card px-3 py-2.5 font-medium">Feature</th>
            {waves.map((w) => <th scope="col" key={w} className={cn('px-2 py-2.5 font-medium', band(w))}>Wave {w}</th>)}
          </tr></thead>
          <tbody>
            {rows.map((r) => {
              const done = [...r.cells.values()].reduce((n, c) => n + c.done, 0)
              return (
                <tr key={r.group?.key ?? r.number} className="border-b transition-colors last:border-b-0 hover:bg-accent/30">
                  <th scope="row" className="max-md:static sticky left-0 z-10 bg-card px-3 py-2 text-left align-top leading-5 font-normal">
                    {r.feature ? <Pop label={`Feature #${r.number}`} trigger={
                      <button type="button" className="block w-full truncate py-1 text-left font-semibold hover:underline">{readableTitle(r.feature.title)}</button>
                    }><Details m={m} row={r.feature} /></Pop> : r.group && <>
                      <span className="block py-1 font-semibold [overflow-wrap:anywhere]">{r.group.url ? <a href={r.group.url} target="_blank" rel="noopener noreferrer" className="scroll-my-24 underline decoration-faint hover:decoration-foreground sm:scroll-my-14">{r.group.title}</a> : r.group.title}</span>
                      {r.group.reason && <span className="block pb-1 text-xs text-muted-foreground">{r.group.reason}</span>}
                    </>}
                    <span className="block text-xs text-muted-foreground">{!r.group && `${done} closed · `}{r.left} open</span>
                  </th>
                  {waves.map((w) => {
                    const c = r.cells.get(w)
                    return (
                      <td key={w} className={cn('px-1.5 py-2 align-top', band(w))}>
                        {!!c?.open.length && <ul className="flex flex-wrap gap-1.5">
                          {c.open.map(row => <Square key={row.number} m={m} row={row} wave={w} />)}
                        </ul>}
                      </td>
                    )
                  })}
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {held > 0 && (
        <button type="button" aria-expanded={showHeld} onClick={() => setShowHeld(!showHeld)}
          className="justify-self-start rounded-md border px-3 py-1.5 text-[13px] font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground">
          {showHeld ? `Hide ${plural(held, 'held Feature')}` : `Show ${plural(held, 'held Feature')}`}
        </button>
      )}
    </div>
  )
}

function note(m: Model, row: Row) {
  const { kind, label } = ticketStatus(row)
  return [label, kind === 'blk' && m.waitsText(row), m.blocksText(row)].filter(Boolean).join(' · ')
}

type View = Model['milestones'][number]
const FIRST = 6

function ShowAll({ total, label, children }: { total: number; label: string; children: (limit: number) => ReactNode }) {
  const [all, setAll] = useState(false)
  const limit = all ? total : FIRST
  return (
    <>
      {children(limit)}
      {total > FIRST && (
        <button type="button" aria-expanded={all} onClick={() => setAll(!all)}
          className="justify-self-start rounded-md px-1.5 py-0.5 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground">
          {all ? `Show fewer ${label}` : `Show all ${total} ${label}`}
        </button>
      )}
    </>
  )
}

function TicketsView({ m, v }: { m: Model; v: View }) {
  if (!v.tickets.length) return <Empty>No open tickets.</Empty>
  return (
    <div className="grid gap-3">
      {v.tickets.map((g) => (
        <section key={g.kind} aria-label={KIND_LABEL[g.kind]} className="grid gap-0.5">
          <h4 className="flex items-center gap-1.5 text-xs font-semibold"><Mark kind={g.kind} className="size-3.5" />{KIND_LABEL[g.kind]} · {g.rows.length}</h4>
          <ShowAll total={g.rows.length} label="tickets">
            {(limit) => <ul className="-mx-1.5 grid">{g.rows.slice(0, limit).map((row) => <TicketButton key={row.number} m={m} row={row} status={note(m, row)} compact />)}</ul>}
          </ShowAll>
        </section>
      ))}
    </div>
  )
}

function FeatureRow({ m, f, s }: { m: Model; f: Row; s: FeatureState }) {
  const total = s.tickets.length
  const kind = featureReadiness(f, s.tickets)
  const label = kind === 'done' ? 'Done' : KIND_LABEL[kind]
  return (
    <Pop label={`Feature #${f.number}`} trigger={
      <button type="button" aria-label={`${readableTitle(f.title)}, ${label}, ${total ? `${s.done} of ${total} tickets closed` : 'not split into tickets yet'}`} className={rowButton}>
        <Mark kind={kind} />
        <span className="text-[13px] font-semibold [overflow-wrap:anywhere] sm:truncate">{readableTitle(f.title)}</span>
        {total > 0 ? (
          <span className="flex items-center gap-2">
            <span aria-hidden className="h-1.5 w-10 overflow-hidden rounded-full bg-border"><span className="block h-full bg-done" style={{ width: `${(100 * s.done) / total}%` }} /></span>
            <span className="w-9 text-right text-xs text-muted-foreground"><b className="font-semibold text-foreground">{s.done}</b>/{total}</span>
          </span>
        ) : <span className="rounded-[5px] border border-dashed border-faint px-1.5 text-xs whitespace-nowrap text-muted-foreground">not ticketed</span>}
      </button>
    }><Details m={m} row={f} slice={s} /></Pop>
  )
}

function FeaturesView({ m, v }: { m: Model; v: View }) {
  if (!v.features.length && !v.loose.length) return <Empty>No open Features.</Empty>
  const kids = (rows: Row[]) => (
    <ul className="ml-[11px] grid border-l pl-2">{rows.map((row) => <TicketButton key={row.number} m={m} row={row} status={note(m, row)} compact />)}</ul>
  )
  return (
    <div className="grid gap-1">
      <ShowAll total={v.features.length} label="Features">
        {(limit) => (
          <ul className="-mx-1.5 grid gap-1.5">
            {v.features.slice(0, limit).map(({ f, s }) => (
              <li key={f.number}><FeatureRow m={m} f={f} s={m.featureState(f)} />{kids(s.tickets.filter(isOpen).sort((a, b) => a.number - b.number))}</li>
            ))}
            {v.groups.map(({ placement, rows }) => (
              <li key={placement.key}>
                <p className="px-1.5 py-1.5 text-[13px] font-semibold">{placement.title}{placement.reason && <span className="block text-xs font-normal text-muted-foreground">{placement.reason}</span>}</p>
                {kids(rows)}
              </li>
            ))}
          </ul>
        )}
      </ShowAll>
    </div>
  )
}

function Gates({ m, v }: { m: Model; v: View }) {
  if (!v.gates.length) return <p className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"><Check aria-hidden className="size-3.5" strokeWidth={2.5} />Nothing in another milestone blocks it</p>
  return (
    <div className="grid gap-1">
      <h4 className="text-xs font-medium text-muted-foreground">Waits on {v.gates.length} from other milestones</h4>
      <ul className="-mx-1.5 grid">{v.gates.slice(0, 5).map((g) => <TicketButton key={g.number} m={m} row={g} note={g.milestone?.title ?? 'no milestone'} />)}</ul>
      {v.gates.length > 5 && <p className="text-xs text-muted-foreground">and {v.gates.length - 5} more</p>}
    </div>
  )
}

export function Milestones({ m }: { m: Model }) {
  if (!m.milestones.length) return <Empty>No open milestones have open issues.</Empty>
  return (
    <ol className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,24rem),1fr))] gap-4">
      {m.milestones.map((v) => (
        <li key={v.milestone.number} aria-label={v.milestone.title} className="grid min-w-0 content-start gap-4 rounded-xl border bg-card p-5">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
            <h3 className="min-w-0 text-[15px] font-bold [overflow-wrap:anywhere]">{v.milestone.title}</h3>
            <span className="ml-auto text-right text-[13px] whitespace-nowrap text-muted-foreground">
              <b className="font-semibold text-foreground">{percentClosed(v.closed, v.total, v.open.remaining)}%</b> · {v.closed}/{v.total} closed
            </span>
          </div>
          <StatusBar t={v.open} closed={v.closed} />
          <div className="border-t pt-3">
            <Views label={`${v.milestone.title} view`} views={[
              { value: 'tickets', label: `Tickets · ${v.tickets.reduce((n, g) => n + g.rows.length, 0)}`, content: <TicketsView m={m} v={v} /> },
              { value: 'features', label: `Features · ${v.features.length + v.groups.filter(g => g.placement.standalone).length}`, content: <FeaturesView m={m} v={v} /> },
            ]} />
          </div>
          <div className="border-t pt-3"><Gates m={m} v={v} /></div>
        </li>
      ))}
    </ol>
  )
}
