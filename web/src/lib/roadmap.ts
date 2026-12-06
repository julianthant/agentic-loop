// Builds the roadmap view (states, waves, feature roll-ups, milestone gates, Now) from one project's rows.
import { ago } from './panels.ts'
import { isOpen, stageOf, type Lease, type Milestone, type Ref, type Row } from './model.ts'

// Each state has its own shape as well as its colour; see Mark in ui.tsx.
export type Kind = 'you' | 'run' | 'blk' | 'held' | 'ready'
export const KINDS: Kind[] = ['you', 'run', 'blk', 'held', 'ready']
export const KIND_LABEL: Record<Kind, string> = { you: 'Needs you', run: 'In progress', blk: 'Blocked', held: 'Held', ready: 'Available' }
const RANK: Record<Kind, number> = { you: 0, run: 1, ready: 2, blk: 3, held: 4 }
export const STAGES = ['Code', 'Task CI', 'Review', 'Merge'] as const
export type Checkpoint = 'pending' | 'active' | 'done' | 'failed'

const refOpen = (ref: Ref) => ref.state.toLowerCase() === 'open'
export const isFeature = (row: Row) => row.type?.name === 'Feature' || row.sub_issues.length > 0
export const newestLease = (row: Row): Lease | undefined => [...row.leases].sort((a, b) => b.updated_at - a.updated_at)[0]
const byNumber = (a: Row, b: Row) => a.number - b.number

// "claude-sonnet-5-5" -> "Sonnet 5.5": drop the agent word, join digit runs with a dot, capitalise the rest.
const shortModel = (model: string, agent: string) =>
  model.replace(new RegExp(`^${agent}-`, 'i'), '').split('-').reduce<string[]>((out, w) => {
    if (/^\d+$/.test(w) && /^[\d.]+$/.test(out[out.length - 1] ?? 'x')) out[out.length - 1] += `.${w}`
    else out.push(/^\d/.test(w) ? w : w[0].toUpperCase() + w.slice(1))
    return out
  }, []).join(' ')

export const STALE_LEASE = 600 // seconds; the prompt age after which a lease reads as stale

// Two lines for a lease: `top` role and model; `items` account, host, age and restarts, each kept whole; `route` for the tooltip.
export function whoParts(l: Lease, now: number, coder = l) {
  const [agent = '', model, effort] = (l.session?.route ?? '').split('/')
  const role = l.role[0].toUpperCase() + l.role.slice(1)
  const top = [role, [model && shortModel(model, agent), effort].filter(Boolean).join(' ')].filter(Boolean).join(' · ')
  const age = ago(l.updated_at, now)
  const items = [
    l.session?.account?.replace(new RegExp(`^${agent}-`), ''), l.session?.host, age,
    coder.restarts > 0 && `${coder.restarts} restart${coder.restarts === 1 ? '' : 's'}`,
    !!coder.escalations && `${coder.escalations} escalation${coder.escalations === 1 ? '' : 's'}`,
  ].filter((x): x is string => !!x)
  return { top, items, ageIndex: items.indexOf(age), stale: now - l.updated_at > STALE_LEASE, route: l.session?.route ?? undefined }
}

// Needs you first, then a lease or In Progress card, then Held (the rule the loop uses), then open blockers.
export function kindOf(row: Row): Kind {
  if (row.card?.stage?.name === 'Needs you') return 'you'
  if (row.leases.length || row.card?.status?.name === 'In Progress') return 'run'
  if (stageOf(row) === 'Held') return 'held'
  return (row.blocked_by ?? []).some(refOpen) ? 'blk' : 'ready'
}

// Where a card or lease stage sits on Code → Task CI → Review → Merge.
export const stepOf = (stage: string) => (/merg/i.test(stage) ? 3 : /review/i.test(stage) ? 2 : /\bci\b/i.test(stage) ? 1 : 0)

// The card stage leads; when it says Needs you the lease stage shows where work stopped. A merged PR finishes the track.
export function trackOf(row: Row): Checkpoint[] | null {
  const card = row.card?.stage?.name ?? null
  const lease = newestLease(row)
  const pull = row.pull_request
  if (!isOpen(row) || (!card && !lease && !pull)) return null
  if (pull?.merged_at) return ['done', 'done', 'done', 'done']
  const stage = card && card !== 'Needs you' ? card : lease?.stage ?? null
  const at = stage ? stepOf(stage) : pull ? 1 : 0
  return STAGES.map((_, i) => (i < at ? 'done' : i > at ? 'pending' : card === 'Needs you' ? 'failed' : 'active'))
}

export type Tally = { total: number; done: number; remaining: number } & Record<Kind, number>
export function tally(list: Row[]): Tally {
  const open = list.filter(isOpen)
  const t = { total: list.length, done: list.length - open.length, remaining: open.length } as Tally
  for (const k of KINDS) t[k] = open.filter((row) => kindOf(row) === k).length
  return t
}

// Tickets in the project: every milestone's total plus the served tickets that sit in none.
export const projectTotals = (views: { closed: number; total: number }[], stray: Row[]) => {
  const total = views.reduce((n, v) => n + v.total, 0) + stray.length
  const done = views.reduce((n, v) => n + v.closed, 0) + stray.filter((t) => !isOpen(t)).length
  return { total, remaining: total - done }
}

export type Cell = { done: number; open: Row[] }
export type GridRow = { feature: Row | null; number: number; cells: Map<number, Cell>; left: number; you: boolean; run: boolean; held: boolean }
export type FeatureState = { kind: Kind | 'done'; tickets: Row[]; done: number; running: number; waits: Row[]; frees: Row[] }

export function build(rows: Row[], milestones: Milestone[], repo: string) {
  const local = (ref: Ref) => !ref.repository || ref.repository.nameWithOwner.toLowerCase() === repo.toLowerCase()
  const by = new Map(rows.map((row) => [row.number, row]))
  const find = (ref: Ref | null) => (ref && local(ref) ? by.get(ref.number) : undefined)
  const kids = new Map<number, Row[]>()
  for (const row of rows) {
    const parent = find(row.parent)
    if (parent) kids.set(parent.number, [...(kids.get(parent.number) ?? []), row])
  }
  // A work item is a ticket, or a Feature not split into tickets yet.
  const ticketed = (row: Row) => row.sub_issues.length > 0
  const items = rows.filter((row) => !ticketed(row))
  const tickets = rows.filter((row) => !isFeature(row))
  const features = rows.filter(isFeature)
  const msOf = (row: Row) => row.milestone?.number ?? null
  const blockers = (row: Row) => (row.blocked_by ?? []).filter(refOpen).map(find).filter((b): b is Row => !!b)
  const unblocks = new Map<number, Row[]>()
  for (const row of rows) if (isOpen(row)) for (const b of blockers(row)) unblocks.set(b.number, [...(unblocks.get(b.number) ?? []), row])
  const holds = (n: number) => unblocks.get(n)?.length ?? 0

  // Wave = 1 + the longest blocked_by chain of tickets in front of a ticket, open or closed.
  const memo = new Map<number, number>()
  const waveOf = (row: Row, path = new Set<number>()): number => {
    const known = memo.get(row.number)
    if (known) return known
    if (path.has(row.number)) return 1
    path.add(row.number)
    let w = 1
    for (const ref of row.blocked_by ?? []) {
      const b = find(ref)
      // A blocker outside the feed (an old closed issue or another repository's) still stands one wave ahead.
      if (!b) w = Math.max(w, 2)
      else if (!isFeature(b)) w = Math.max(w, 1 + waveOf(b, path))
    }
    path.delete(row.number)
    memo.set(row.number, w)
    return w
  }

  // A Feature rolls up its open tickets: Needs you > In progress > Ready > Blocked > Held; Waits lists blockers outside it.
  const featureState = (f: Row, slice?: Row[]): FeatureState => {
    const list = slice ?? kids.get(f.number) ?? []
    const open = list.filter(isOpen)
    const src = ticketed(f) ? open : isOpen(f) ? [f] : []
    const own = new Set([f.number, ...list.map((t) => t.number)])
    const kinds = src.map(kindOf).sort((a, b) => RANK[a] - RANK[b])
    const waits = [...new Map(src.flatMap(blockers).filter((b) => !own.has(b.number)).map((b) => [b.number, b])).values()]
    const frees = [...new Map([f, ...list].flatMap((x) => unblocks.get(x.number) ?? []).filter((x) => !own.has(x.number)).map((x) => [x.number, x])).values()]
    return { kind: kinds[0] ?? 'done', tickets: list, done: list.length - open.length, running: kinds.filter((k) => k === 'run').length, waits, frees }
  }

  const views = milestones.map((ms) => {
    const list = items.filter((row) => msOf(row) === ms.number)
    const feats = features.filter(isOpen).flatMap((f) => {
      if (!ticketed(f)) return msOf(f) === ms.number ? [{ f, s: featureState(f, []) }] : []
      const here = (kids.get(f.number) ?? []).filter((t) => msOf(t) === ms.number)
      return here.some(isOpen) ? [{ f, s: featureState(f, here) }] : []
    }).sort((a, b) => rank(a.s.kind) - rank(b.s.kind) || a.f.number - b.f.number)
    const gate = new Map<number, Row>() // open blockers that live in another milestone
    for (const row of list.filter(isOpen)) for (const b of blockers(row)) if (msOf(b) !== ms.number) gate.set(b.number, b)
    // Totals are the milestone's Task and Bug counts from tracking, complete however old; without them they come from the served rows.
    // Per-state segments always come from the open rows, which are all served.
    const mine = list.filter((row) => !isFeature(row))
    const open = mine.filter(isOpen)
    const closed = ms.tickets ? ms.tickets.closed : mine.length - open.length
    return {
      milestone: ms, closed, total: ms.tickets ? ms.tickets.open + ms.tickets.closed : mine.length, open: tally(mine), features: feats,
      // Open tickets by state for the Tickets view; tickets with no Feature for the end of the Features view.
      tickets: KINDS.map((kind) => ({ kind, rows: open.filter((t) => kindOf(t) === kind).sort((a, b) => holds(b.number) - holds(a.number) || byNumber(a, b)) })).filter((g) => g.rows.length),
      loose: open.filter((t) => !find(t.parent)).sort(byNumber),
      gates: [...gate.values()].sort((a, b) => holds(b.number) - holds(a.number) || a.number - b.number),
    }
  })

  // The graph for some milestones (none picked = all): only their tickets, with waves still counted across the project.
  const graph = (picked: number[]) => {
    const keep = (t: Row) => !isFeature(t) && (!picked.length || picked.includes(msOf(t) ?? -1))
    const grid: GridRow[] = features.filter((f) => isOpen(f) && kids.has(f.number)).map((f) => gridRow(f, kids.get(f.number)!.filter(keep), waveOf))
    const loose = tickets.filter((t) => isOpen(t) && !find(t.parent) && keep(t))
    if (loose.length) grid.push(gridRow(null, loose, waveOf))
    const rows = grid.filter((r) => r.cells.size > 0 && (r.left > 0 || picked.length > 0))
      .sort((a, b) => +!a.feature - +!b.feature || +a.held - +b.held || +b.you - +a.you || +b.run - +a.run || a.left - b.left || a.number - b.number)
    return { rows, maxWave: Math.max(1, ...rows.flatMap((r) => [...r.cells.keys()])) }
  }
  const { rows: grid, maxWave } = graph([])

  const open = tickets.filter(isOpen)
  const of = (k: Kind) => open.filter((t) => kindOf(t) === k)
  const step = (t: Row) => trackOf(t)?.findIndex((c) => c !== 'done') ?? -1
  const now = open.filter((t) => kindOf(t) === 'run' || (kindOf(t) === 'you' && (t.leases.length > 0 || t.card?.status?.name === 'In Progress')))
    .sort((a, b) => rank(kindOf(a)) - rank(kindOf(b)) || step(b) - step(a) || a.number - b.number)
  const sections = [...milestones.map((ms) => ({ name: ms.title, number: ms.number as number | null })), { name: 'No milestone', number: null }]
    .map((s) => ({ ...s, rows: now.filter((t) => msOf(t) === s.number) })).filter((s) => s.rows.length)

  return {
    by, kids, find, msOf, holds, unblocks, blockers, featureState, waveOf,
    overall: tally(tickets), project: projectTotals(views, tickets.filter((t) => !milestones.some((ms) => ms.number === msOf(t)))), milestones: views, grid, maxWave, graph, now, sections,
    ready: of('ready').sort((a, b) => holds(b.number) - holds(a.number) || byNumber(a, b)),
    blocked: of('blk').sort((a, b) => blockers(a).length - blockers(b).length || holds(b.number) - holds(a.number) || byNumber(a, b)),
    held: of('held').sort(byNumber),
    you: of('you').length,
  }
}
export type Model = ReturnType<typeof build>

const rank = (k: Kind | 'done') => (k === 'done' ? 9 : RANK[k])

function gridRow(feature: Row | null, list: Row[], waveOf: (row: Row) => number): GridRow {
  const cells = new Map<number, Cell>()
  for (const t of list) {
    const w = waveOf(t), cell = cells.get(w) ?? { done: 0, open: [] }
    if (isOpen(t)) cell.open.push(t)
    else cell.done++
    cells.set(w, cell)
  }
  for (const cell of cells.values()) cell.open.sort((a, b) => RANK[kindOf(a)] - RANK[kindOf(b)] || byNumber(a, b))
  const open = list.filter(isOpen)
  return {
    feature, cells, left: open.length, number: feature?.number ?? Infinity,
    you: open.some((t) => kindOf(t) === 'you'), run: open.some((t) => kindOf(t) === 'run'),
    held: open.length > 0 && open.every((t) => kindOf(t) === 'held'),
  }
}

// The text after the last " / " of a ticket title, which drops its feature / lane prefix.
export const shortTitle = (row: Row) => row.title.split(' / ').pop()!
