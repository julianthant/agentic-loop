import { isMerged, isOpen, type Row } from '../lib/model.ts'
import { useState, type ReactNode } from 'react'
import { KIND_LABEL, kindOf, statusOf, type FeatureState, type Model } from '../lib/roadmap.ts'
import { Details, Halt, IssueLink, RoundNotes, Square, StageTrack, TicketButton, Who } from './details.tsx'
import { Check, ChevronDown } from 'lucide-react'
import { DropdownMenu as M } from 'radix-ui'
import { Closed, Empty, Legend, Mark, Pop, StatusBar, Views, cn, rowButton } from './ui.tsx'

function Status({ m, row }: { m: Model; row: Row }) {
  const s = statusOf(row)
  return (
    <div className="grid gap-0.5">
      <span className="inline-flex items-center gap-1.5 text-[13px]"><Mark kind={isOpen(row) ? kindOf(row) : 'done'} className="size-3.5" />{isOpen(row) || isMerged(row) ? s.label : 'Closed'}</span>
      <RoundNotes status={s} />
      <Chain m={m} row={row} />
      <Halt m={m} row={row} />
    </div>
  )
}

function Chain({ m, row }: { m: Model; row: Row }) {
  const kind = kindOf(row)
  const waits = kind === 'wait' || kind === 'blk' ? m.waitsText(row) : null
  const blocks = m.blocksText(row)
  return (
    <>
      {waits && <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">{waits}</p>}
      {blocks && <p className="text-xs font-medium text-foreground [overflow-wrap:anywhere]">{blocks}</p>}
    </>
  )
}

const Title = ({ m, row }: { m: Model; row: Row }) => {
  const parent = m.find(row.parent)
  return (
    <div className="min-w-0">
      <IssueLink row={row} className="font-semibold [overflow-wrap:anywhere]">{row.title}</IssueLink>
      <p className="text-xs text-muted-foreground">#{row.number}{parent && ` · ${parent.title}`}</p>
    </div>
  )
}

type Section = { name: string; rows: Row[] }
export function ActiveTable({ m, sections }: { m: Model; sections: Section[] }) {
  return <>{sections.length ? <Active m={m} sections={sections} /> : <Empty>No ticket is active right now.</Empty>}</>
}

export function NextUp({ m, note }: { m: Model; note: string | null }) {
  return (
    <div className="grid gap-4">
      {note && <p role="status" className="text-[13px] text-muted-foreground">{note}</p>}
      {m.next.length > 0 && (
        <ol aria-label="Starts next, in order" className="-mx-1.5 grid">
          {m.next.map((row, i) => <TicketButton key={row.number} m={m} row={row} label={`${i + 1}. ${row.title}`} note={`#${row.number} · ${row.milestone?.title ?? ''}`} />)}
        </ol>
      )}
      {m.nextWaiting.length > 0 && (
        <section aria-labelledby="h-next-waiting" className="grid gap-1 border-t pt-3">
          <h3 id="h-next-waiting" className="text-xs font-medium text-muted-foreground">Waiting · {m.nextWaiting.length}</h3>
          <ul className="-mx-1.5 grid">
            {m.nextWaiting.map((w) => <TicketButton key={w.row.number} m={m} row={w.row} note={w.reason} />)}
          </ul>
        </section>
      )}
    </div>
  )
}

function Active({ m, sections }: { m: Model; sections: Section[] }) {
  const head = (s: Section) => <><span className="font-semibold">{s.name}</span> <span className="text-xs font-normal text-muted-foreground">· {s.rows.length}</span></>
  return (
    <>
      <div className="grid gap-4 md:hidden">
        {sections.map((s) => (
          <section key={s.name} aria-label={s.name}>
            <h3 className="rounded-md bg-muted px-2 py-1.5 text-[13px]">{head(s)}</h3>
            <ul>{s.rows.map((row) => (
              <li key={row.number} className="grid gap-2 border-b py-3 last:border-b-0">
                <Title m={m} row={row} /><Status m={m} row={row} /><StageTrack row={row} compact /><Who row={row} />
              </li>
            ))}</ul>
          </section>
        ))}
      </div>
      <table className="w-full border-collapse text-[13px] max-md:hidden">
        <thead><tr className="border-b text-left text-xs text-muted-foreground">
          <th className="py-2 pr-3 font-medium">Ticket</th><th className="py-2 pr-3 font-medium">Stage</th>
          <th className="py-2 pr-3 font-medium">Status</th><th className="py-2 font-medium">Who</th>
        </tr></thead>
        {sections.map((s) => (
          <tbody key={s.name}>
            <tr><th scope="rowgroup" colSpan={4} className="bg-muted px-2 py-1.5 text-left text-[13px]">{head(s)}</th></tr>
            {s.rows.map((row) => (
              <tr key={row.number} className="border-b align-top last:border-b-0">
                <td className="max-w-[340px] py-2.5 pr-3"><Title m={m} row={row} /></td>
                <td className="py-2.5 pr-3"><StageTrack row={row} /></td>
                <td className="max-w-[320px] py-2.5 pr-3"><Status m={m} row={row} /></td>
                <td className="py-2.5"><Who row={row} /></td>
              </tr>
            ))}
          </tbody>
        ))}
      </table>
    </>
  )
}

export function RoadmapGrid({ m }: { m: Model }) {
  const [showHeld, setShowHeld] = useState(false)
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
      <div className={cn('overflow-x-auto rounded-lg border max-md:[mask-image:linear-gradient(to_right,black_85%,transparent)]', !rows.length && 'hidden')}>
        <table className="w-full table-fixed border-collapse text-[13px]" style={{ minWidth: 200 + waves.length * 120 }}>
          <caption className="sr-only">Open tickets by Feature and wave. A wave is one more than the longest chain of tickets blocking it.</caption>
          <colgroup><col className="w-[260px] max-md:w-[160px]" />{waves.map((w) => <col key={w} />)}</colgroup>
          <thead><tr className="border-b text-left text-xs text-muted-foreground">
            <th scope="col" className="sticky left-0 z-10 bg-card px-3 py-2.5 font-medium">Feature</th>
            {waves.map((w) => <th scope="col" key={w} className={cn('px-2 py-2.5 font-medium', band(w))}>Wave {w}</th>)}
          </tr></thead>
          <tbody>
            {rows.map((r) => {
              const done = [...r.cells.values()].reduce((n, c) => n + c.done, 0)
              return (
                <tr key={r.number} className="border-b transition-colors last:border-b-0 hover:bg-accent/30">
                  <th scope="row" className="sticky left-0 z-10 bg-card px-3 py-2 text-left font-normal">
                    {r.feature ? <Pop trigger={
                      <button type="button" className="block w-full truncate text-left font-semibold hover:underline">{r.feature.title}</button>
                    }><Details m={m} row={r.feature} /></Pop> : <span className="font-semibold text-muted-foreground">Not in a Feature</span>}
                    <span className="block text-xs text-muted-foreground">{done} closed · {r.left} open</span>
                  </th>
                  {waves.map((w) => {
                    const c = r.cells.get(w)
                    return (
                      <td key={w} className={cn('px-1.5 py-1 align-middle', band(w))}>
                        {c && <span className="flex flex-wrap items-center gap-0.5">
                          {c.done > 0 && <span className="mr-1"><Closed n={c.done} label={`${c.done} closed in wave ${w}`} /></span>}
                          {c.open.map((row) => <Square key={row.number} m={m} row={row} wave={w} />)}
                        </span>}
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
          {showHeld ? `Hide ${held} held Features` : `Show ${held} held Features`}
        </button>
      )}
    </div>
  )
}

function note(m: Model, row: Row) {
  const kind = kindOf(row)
  const blocks = m.blocksText(row)
  if (kind === 'ready' && !row.round) return blocks ?? 'blocks none'
  const base = !row.round && (kind === 'blk' || kind === 'wait') ? m.waitsText(row) ?? statusOf(row).label : statusOf(row).label
  return blocks ? `${base} · ${blocks}` : base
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
            {(limit) => <ul className="-mx-1.5 grid">{g.rows.slice(0, limit).map((row) => <TicketButton key={row.number} m={m} row={row} note={note(m, row)} />)}</ul>}
          </ShowAll>
        </section>
      ))}
    </div>
  )
}

function FeatureRow({ m, f, s }: { m: Model; f: Row; s: FeatureState }) {
  const total = s.tickets.length
  const label = s.kind === 'done' ? 'Done' : KIND_LABEL[s.kind]
  return (
    <Pop trigger={
      <button type="button" aria-label={`${f.title}, ${label}, ${total ? `${s.done} of ${total} tickets closed` : 'not split into tickets yet'}`} className={rowButton}>
        <Mark kind={s.kind} />
        <span className="truncate text-[13px] font-semibold">{f.title}</span>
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
    <ul className="ml-[11px] grid border-l pl-2">{rows.map((row) => <TicketButton key={row.number} m={m} row={row} note={note(m, row)} />)}</ul>
  )
  return (
    <div className="grid gap-1">
      <ShowAll total={v.features.length} label="Features">
        {(limit) => (
          <ul className="-mx-1.5 grid gap-1.5">
            {v.features.slice(0, limit).map(({ f, s }) => (
              <li key={f.number}><FeatureRow m={m} f={f} s={s} />{kids(s.tickets.filter(isOpen).sort((a, b) => a.number - b.number))}</li>
            ))}
            {v.loose.length > 0 && <li><p className="px-1.5 py-1.5 text-[13px] font-semibold text-muted-foreground">Not in a Feature</p>{kids(v.loose)}</li>}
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
  if (!m.milestones.length) return <Empty>This project has no open milestones.</Empty>
  return (
    <ol className="grid grid-cols-3 gap-4 max-xl:grid-cols-2 max-md:grid-cols-1">
      {m.milestones.map((v) => (
        <li key={v.milestone.number} aria-label={v.milestone.title} className="grid min-w-0 content-start gap-4 rounded-xl border bg-card p-5">
          <div className="flex items-baseline gap-2">
            <h3 className="min-w-0 text-[15px] font-bold">{v.milestone.title}</h3>
            <span className="ml-auto text-right text-[13px] whitespace-nowrap text-muted-foreground">
              <b className="text-xl font-bold text-foreground">{v.total ? Math.round((100 * v.closed) / v.total) : 0}%</b> · {v.closed}/{v.total} closed
            </span>
          </div>
          <StatusBar t={v.open} closed={v.closed} />
          <div className="border-t pt-3">
            <Views label={`${v.milestone.title} view`} views={[
              { value: 'tickets', label: `Tickets · ${v.tickets.reduce((n, g) => n + g.rows.length, 0)}`, content: <TicketsView m={m} v={v} /> },
              { value: 'features', label: `Features · ${v.features.length}`, content: <FeaturesView m={m} v={v} /> },
            ]} />
          </div>
          <div className="border-t pt-3"><Gates m={m} v={v} /></div>
        </li>
      ))}
    </ol>
  )
}
