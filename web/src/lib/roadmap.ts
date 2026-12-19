import { ago, parkedReason, span, refState, type CustodyResource, type IssueRef, type LoopState } from './panels.ts'
import { groupRows, placementOf as place, type Placement } from './explain.ts'
import { awaitsOperator, decisionsOf, fleetWait, holdLabel, isCoordination, isFailed, isFeature, isMerged, isOpen, isTicket, personWait, settled, stageOf, type Harness, type Lease, type Milestone, type Ref, type Row } from './model.ts'
import { displayKind, plannedKind, ticketRows, unlistedRow } from './ticket-plan.ts'
import { nextUp } from './next-up.ts'
import { custodyWait, isCustodyWait, stepNow, withStanding } from './standing.ts'

export type Kind = 'you' | 'run' | 'blk' | 'wait' | 'held' | 'ready'
export const KINDS: Kind[] = ['you', 'run', 'blk', 'wait', 'held', 'ready']
export const KIND_LABEL = { you: 'Needs you', run: 'In progress', blk: 'Blocked', wait: 'Waiting', held: 'Held', ready: 'Available' } as const satisfies Record<Kind, string>
const RANK: Record<Kind, number> = { you: 0, run: 1, ready: 2, blk: 3, wait: 4, held: 5 }
export const STAGES = ['Code', 'Task CI', 'Review', 'Merge'] as const
export type Checkpoint = 'pending' | 'active' | 'done' | 'failed' | 'waiting'

const refOpen = (ref: Ref) => ref.state.toLowerCase() === 'open'
export type LiveLease = Lease & { issue?: number; repository?: string; started_at?: number }
export type Live = { leases?: LiveLease[]; loop?: LoopState | null }
const byUpdate = (row: Row): LiveLease[] => [...row.leases].sort((a, b) => b.updated_at - a.updated_at)
export const newestLease = (row: Row): Lease | undefined => byUpdate(row)[0]
const byNumber = (a: Row, b: Row) => a.number - b.number
export const ticketKind = (row: Row) => displayKind(row, kindOf(row))
const busy = (v: { tickets: { rows: Row[] }[] }) => v.tickets.some(g => g.rows.some(row => ['run', 'you'].includes(kindOf(row))))

const shortModel = (model: string, agent: string) =>
  model.replace(new RegExp(`^${agent}-`, 'i'), '').split('-').reduce<string[]>((out, w) => {
    if (/^\d+$/.test(w) && /^[\d.]+$/.test(out[out.length - 1] ?? 'x')) out[out.length - 1] += `.${w}`
    else out.push(/^\d/.test(w) ? w : w[0].toUpperCase() + w.slice(1))
    return out
  }, []).join(' ')

export const STALE_LEASE = 600
export function workerState(h: Harness | null | undefined, now: number) {
  if (!h) return undefined
  const turn = h.turn
  const deadlines = Object.values(turn?.tools ?? {})
  const exited = h.observed_at != null && now - h.observed_at <= 180 &&
    (['dead', 'exited'].includes(h.liveness ?? '') || ['exited', 'released'].includes(h.terminal_state ?? ''))
  let state = h.liveness === 'live' ? h.activity ?? 'live' : h.liveness ?? 'unknown'
  if (exited) state = 'exited'
  else if (deadlines.length) state = deadlines.some((deadline) => now >= deadline) ? 'tool call overdue' : 'in tool call'
  else if (turn) state = turn.phase
  else if (h.waiting) state = 'waiting'
  return { state, at: (turn?.at ?? Math.max(h.output_at ?? 0, h.progress_at ?? 0)) || null }
}

const RESTING = ['idle', 'waiting', 'live']
const WORKER_STATE: Record<string, string> = { exited: 'Worker exited', dead: 'Worker exited', unknown: 'Worker state unknown', live: 'Worker live' }
const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1)

export function whoParts(l: LiveLease, now: number, coder = l, queued?: string | null, waiting = !!queued) {
  const [agent = '', model, effort] = (l.session?.route ?? '').split('/')
  const top = [capital(l.role), [model && shortModel(model, agent), effort].filter(Boolean).join(' ')].filter(Boolean).join(' · ')
  const worker = workerState(l.harness, now)
  const resting = waiting && !!worker && RESTING.includes(worker.state)
  const updated = ago(l.updated_at, now)
  const active = worker?.at ? ago(worker.at, now) : null
  const item = (text: string | false | null | undefined, warn = false) => (text ? [{ text, warn }] : [])
  const items = [
    ...item(l.session?.account?.replace(new RegExp(`^${agent}-`), '')), ...item(l.session?.host),
    ...item(l.started_at != null && `On ticket ${span(now - l.started_at)}`),
    ...item(worker && (resting ? 'Waiting' : WORKER_STATE[worker.state] ?? capital(worker.state)), !!worker && ['exited', 'dead', 'tool call overdue'].includes(worker.state)),
    ...item(!queued && `Last lease update ${active === updated ? 'and activity ' : ''}${updated}`, !resting && now - l.updated_at > STALE_LEASE),
    ...item(active ? (queued || active !== updated) && `Last activity ${active}` : 'Last activity unknown'),
    ...item(l.same_model_fallback && 'Same-model fallback'),
    ...item(coder.restarts > 0 && `${coder.restarts} restart${coder.restarts === 1 ? '' : 's'}`),
    ...item(!!coder.escalations && `${coder.escalations} escalation${coder.escalations === 1 ? '' : 's'}`),
  ]
  return { top, items, route: l.session?.route ?? undefined }
}

export const whoOf = (row: Row, now: number) => {
  const waiting = ['you', 'wait'].includes(kindOf(row))
  return byUpdate(row).map((l) => whoParts(l, now, row.leases.find((c) => c.role === 'coder'), row.parked, waiting))
}

const inBatch = (row: Row) => !row.leases.length && !!holdLabel(row)
const heldLabel = (row: Row) => (isFailed(row) ? 'Failed' : row.batch ? `Held in batch #${row.batch}` : KIND_LABEL.held)
const hasWork = (row: Row) => row.leases.length > 0 || row.card?.status?.name === 'In Progress'
const DEPENDENCY_WAIT = /^waiting on:\s*(?:issue\s*:|ticket\s*:|(?:[\w.-]+\/[\w.-]+)?#\d|https:\/\/github\.com\/)/i
const SEAT_WAIT = /^(?:base conflict:\s*)?(?:waiting (?:on|for)\s*:?\s*(?:an? |the )?(?:free )?(?:coder|reviewer|advisor|seat)\b|(?:waiting:\s*)?no free (?:(?:coder|reviewer|advisor) )?(?:seats?|sessions?)\b)/i

const ISSUE_REF = /([\w.-]+\/[\w.-]+)#(\d+)|github\.com\/([\w.-]+\/[\w.-]+)\/(?:issues|pull)\/(\d+)|(?:issue|ticket)\s*:\s*#?(\d+)|#(\d+)/gi
const refsIn = (text: string): IssueRef[] =>
  [...text.matchAll(ISSUE_REF)].map((m) => ({ repository: m[1] ?? m[3] ?? null, number: Number(m[2] ?? m[4] ?? m[5] ?? m[6]) }))
const refKey = ({ repository, number }: IssueRef) => `${repository?.toLowerCase() ?? ''}#${number}`

function dependencyRefs(text: string | null | undefined, waitsOn?: IssueRef[]) {
  if (waitsOn) return waitsOn
  const clean = text?.replaceAll('`', '').trim() ?? ''
  return DEPENDENCY_WAIT.test(clean) ? refsIn(clean) : []
}

const stepText = (row: Row) => settled(row).card?.step?.text?.trim()
const waitRefs = (row: Row) => {
  const round = row.round
  return [...(round ? dependencyRefs(round.blocked, round.waits_on) : []), ...dependencyRefs(stepText(row)), ...(row.attention?.blockers ?? [])]
}

function stateOf(row: Row, ref: IssueRef) {
  const known = row.states?.[refKey(ref)]
  if (known) return known
  const project = ref.repository?.toLowerCase()
  return row.blocked_by?.find((r) => r.number === ref.number &&
    (!project || !r.repository || r.repository.nameWithOwner.toLowerCase() === project))?.state.toLowerCase()
}

const ended = (row: Row, refs: IssueRef[]) => refs.length > 0 && refs.every((ref) => stateOf(row, ref) === 'closed')
const endedText = (row: Row, text: string | null | undefined) => ended(row, dependencyRefs(text))
export const liveBlock = (row: Row) => {
  const round = settled(row).round
  return round?.blocked && !ended(row, dependencyRefs(round.blocked, round.waits_on)) && !isCustodyWait(round.blocked) ? round.blocked : null
}

function waitingReason(row: Row) {
  if (!isOpen(row) || isMerged(row)) return null
  if (row.parked) return row.parked
  const round = settled(row).round
  const step = stepText(row)
  if (round?.blocked) {
    const reason = round.blocked.replaceAll('`', '').trim()
    const refs = dependencyRefs(round.blocked, round.waits_on)
    return (refs.length > 0 || (!round.waits_on && DEPENDENCY_WAIT.test(reason))) && !ended(row, refs) ||
      SEAT_WAIT.test(reason) || custodyWait(row, reason) ? round.blocked : null
  }
  const stepEnded = endedText(row, step)
  if (step && (!round || round.state === 'coding') &&
      ((DEPENDENCY_WAIT.test(step.replaceAll('`', '')) && !stepEnded) || SEAT_WAIT.test(step) || custodyWait(row, step))) return step
  const open = row.leases.length ? [] : (row.blocked_by ?? []).filter(refOpen).map((ref) => ({ repository: ref.repository?.nameWithOwner ?? '', number: ref.number }))
  const refs = row.attention?.state === 'waiting' ? row.attention.blockers : open
  if (refs.length) return `Waits on ${refs.map((ref) => `${ref.repository}#${ref.number}`).join(', ')}`
  return !row.leases.length && !round && !stepEnded && row.attention?.state !== 'answered' && row.card?.stage?.name === 'Waiting' ? step ?? 'Waiting' : null
}

export function kindOf(row: Row): Kind {
  if (isMerged(row) && (row.round || hasWork(row) || row.card?.stage?.name === 'Needs you')) return 'run'
  if (awaitsOperator(row)) return 'you'
  const fleet = fleetWait(row)
  if (fleet || row.parked) return fleet === 'Worker question' ? 'you' : 'wait'
  const planned = plannedKind(row)
  if (planned) return planned
  if ((!row.round && stageOf(settled(row)) === 'Held') || inBatch(row) || (isOpen(row) && isFailed(row))) return 'held'
  if (waitingReason(row)) return 'wait'
  if (row.round) return liveBlock(row) ? 'blk' : 'run'
  return row.leases.length ? 'run' : row.attention?.state === 'answered' ? 'wait' : 'ready'
}

export const stepOf = (stage: string) => (/merg/i.test(stage) ? 3 : /review/i.test(stage) ? 2 : /\bci\b/i.test(stage) ? 1 : 0)
const ROUND_LIMIT = 3
const BLOCKS_SHOWN = 3
const ROUND_STAGES: Record<string, [number, string]> = {
  coding: [0, 'Coding'], fix: [0, 'Waiting for fixes'],
  ci_pending: [1, 'Task CI running'], ci_failed: [1, 'Task CI failed'], ci_retry: [1, 'Task CI retry'],
  ci_green: [2, 'Waiting for review'], reviewing: [2, 'Reviewing'],
  push: [3, 'Ready to land'], landing: [3, 'Landing'], landing_check: [3, 'Landing'], landing_retry: [3, 'Landing retry'],
}

export function waitOf(row: Row) {
  const state = row.round?.state
  if (row.leases.length || !isOpen(row) || awaitsOperator(row)) return null
  const kind = kindOf(row)
  if (kind === 'wait') return waitingReason(row)
  if (kind === 'held') return null
  if (state === 'ci_pending' || state === 'ci_retry') return 'Waiting on task CI'
  if (state === 'ci_green' || state === 'reviewing') return 'Waiting on review'
  return null
}

export type Status = { label: string; step: string | null; counters: string | null; blocked: string | null; signal?: string }
const questionOf = (row: Row) => row.waiting?.questions.find((q) => q.text?.trim())?.text ?? null

export function statusOf(row: Row): Status {
  const status = baseStatus(row)
  return row.signals?.length ? { ...status, signal: row.signals.join(' · ') } : status
}

function baseStatus(row: Row): Status {
  const counters = row.round ? `CI ${row.round.ci_rounds}/${ROUND_LIMIT} · FIX ${row.round.fix_rounds}/${ROUND_LIMIT}` : null
  const recorded = row.card?.step?.text ?? null
  if (isMerged(row)) return { label: 'Merged', step: null, counters, blocked: null }
  if (awaitsOperator(row)) return { label: 'Needs you', step: decisionsOf(row).find((d) => d.text?.trim())?.text ?? recorded, counters, blocked: null }
  const fleet = fleetWait(row)
  if (fleet) return { label: fleet, step: questionOf(row) ?? [row.round?.blocked, recorded].find(personWait) ?? recorded, counters, blocked: null }
  const kind = kindOf(row)
  const { round, card, leases } = settled(row)
  const step = stepNow(row, card?.step?.text)
  const shown = endedText(row, step) ? null : step
  const blocked = liveBlock(row)
  const reason = waitingReason(row)
  if (row.attention?.state === 'answered' && kind !== 'held' && !reason && !blocked && (!round || round.state === 'coding')) return { label: 'Answered', step: shown, counters, blocked: null }
  if (kind === 'wait') return { label: KIND_LABEL.wait, step: reason, counters, blocked: null }
  if (kind === 'held') return { label: heldLabel(row), step: null, counters, blocked: null }
  if (!round) return { label: plannedKind(row) ? KIND_LABEL[kind] : card?.stage?.name ?? KIND_LABEL[kind], step: row.not_started ?? shown, counters: null, blocked: null }
  const coding = round.state === 'coding' && leases.some((l) => l.role === 'coder')
  return { label: kind === 'blk' ? KIND_LABEL.blk : ROUND_STAGES[round.state]?.[1] ?? round.state, step: coding && !blocked ? shown : null, counters, blocked }
}

export function trackOf(row: Row): Checkpoint[] | null {
  const card = row.card?.stage?.name ?? null
  const lease = newestLease(row)
  const pull = row.pull_request
  const round = row.round
  if (!isOpen(row) || (!card && !lease && !pull && !round)) return null
  if (isMerged(row)) return ['done', 'done', 'done', 'done']
  const stage = card && card !== 'Needs you' ? card : lease?.stage ?? null
  const at = (round && ROUND_STAGES[round.state]?.[0]) ?? (stage ? stepOf(stage) : pull ? 1 : 0)
  const kind = kindOf(row)
  const current = kind === 'blk' || round?.state === 'ci_failed' ? 'failed' : kind === 'you' || fleetWait(row) ? 'waiting' : 'active'
  return STAGES.map((_, i) => (i < at ? 'done' : i > at || (kind === 'wait' && !fleetWait(row)) || kind === 'held' ? 'pending' : current))
}

export function trackLabel(track: Checkpoint[]) {
  const at = track.findIndex((state) => state !== 'done')
  return at < 0 ? 'Merged' : STAGES[at]
}

export type Tally = { total: number; done: number; remaining: number } & Record<Kind, number>
export function tally(list: Row[], classify: (row: Row) => Kind = kindOf): Tally {
  const open = list.filter(isOpen)
  const t = { total: list.length, done: list.length - open.length, remaining: open.length } as Tally
  for (const k of KINDS) t[k] = 0
  for (const row of open) t[classify(row)]++
  return t
}

export const projectTotals = (views: { closed: number; total: number }[], stray: Row[]) => {
  const total = views.reduce((n, v) => n + v.total, 0) + stray.length
  const done = views.reduce((n, v) => n + v.closed, 0) + stray.filter((t) => !isOpen(t)).length
  return { total, remaining: total - done }
}

export type Cell = { done: number; open: Row[] }
export type GridRow = { feature: Row | null; group: Placement | null; number: number; cells: Map<number, Cell>; left: number; held: boolean }
export type FeatureState = { kind: Kind | 'done'; tickets: Row[]; done: number; running: number; waits: Row[]; frees: Row[] }

export function build(feed: Row[], milestones: Milestone[], repo: string, custody: CustodyResource[] = [], otherProjects: Record<string, Row[]> = {}, live: Live = {}) {
  const leased = new Map<number, LiveLease[]>()
  for (const l of live.leases ?? [])
    if (l.issue != null && (!l.repository || l.repository.toLowerCase() === repo.toLowerCase())) leased.set(l.issue, [...(leased.get(l.issue) ?? []), l])
  const current = live.leases ? feed.map(row => ({ ...row, leases: leased.get(row.number) ?? [] })) : feed
  const rows = ticketRows(current, repo).map((own) => {
    const parked = parkedReason(settled(own), feed, custody, repo, otherProjects)
    const refs = waitRefs(own)
    const states = Object.fromEntries(refs.flatMap((ref) => {
      const state = refState(ref, own, feed, repo, otherProjects)
      return state ? [[refKey(ref), state] as const] : []
    }))
    const marked = refs.length ? { ...own, states } : own
    return withStanding(parked ? { ...marked, parked } : marked, custody, live.loop?.result, repo, (row) => kindOf(row) === 'ready')
  })
  const listed = new Set(feed.map((row) => row.number))
  const unlisted = [...leased].filter(([n]) => !listed.has(n)).map(([n, leases]) => unlistedRow(repo, n, leases))
  const local = (ref: Ref) => !ref.repository || ref.repository.nameWithOwner.toLowerCase() === repo.toLowerCase()
  const by = new Map(rows.map((row) => [row.number, row]))
  const find = (ref: Ref | null) => (ref && local(ref) ? by.get(ref.number) : undefined)
  const aliases = new Map(by)
  for (const row of rows) for (const n of row.fleet_ticket?.issues ?? []) if (listed.has(n) && !by.has(n)) aliases.set(n, row)
  const lookup = (name: string, n: number) => name.toLowerCase() === repo.toLowerCase() ? aliases.get(n)
    : Object.entries(otherProjects).find(([key]) => key.toLowerCase() === name.toLowerCase())?.[1].find(r => r.number === n)
  const waited = (row: Row) => waitRefs(row).map(ref => lookup(ref.repository ?? repo, ref.number)).filter((r): r is Row => !!r && r !== row && isOpen(r))
  const places = new Map(rows.filter(isTicket).map((row) =>
    [row, place(row, repo, (ref) => lookup(ref.repository?.nameWithOwner ?? repo, ref.number))]))
  const placementOf = (row: Row) => places.get(row) ?? null
  const kids = new Map<number, Row[]>()
  for (const row of rows) {
    const parent = placementOf(row) ? undefined : find(row.parent)
    if (parent) kids.set(parent.number, [...(kids.get(parent.number) ?? []), row])
  }
  const ticketed = (row: Row) => row.sub_issues.length > 0
  const items = rows.filter((row) => isTicket(row) || (isFeature(row) && !ticketed(row)))
  const tickets = rows.filter(isTicket)
  const heads = rows.filter((row) => isFeature(row) || (isCoordination(row) && kids.has(row.number)))
  const openWork = (f: Row) => !!kids.get(f.number)?.some((t) => isOpen(t) && isTicket(t))
  const msOf = (row: Row) => row.milestone?.number ?? null
  const unseen = (row: Row) => (row.attention?.blockers ?? []).filter((ref) => !lookup(ref.repository, ref.number))
    .map((ref) => ({ ...unlistedRow(ref.repository, ref.number, []), card: { stage: { name: 'Open' } } }))
  const blockers = (row: Row) => [...new Set([...(row.blocked_by ?? []).filter(refOpen).map(find).filter((b): b is Row => !!b), ...waited(row), ...unseen(row)])]
  const unblocks = new Map<number, Row[]>()
  for (const row of rows) if (isOpen(row)) for (const b of blockers(row)) if (by.get(b.number) === b) unblocks.set(b.number, [...(unblocks.get(b.number) ?? []), row])
  const holds = (n: number) => unblocks.get(n)?.length ?? 0
  const blocksText = (row: Row) => {
    const deps = (unblocks.get(row.number) ?? []).map((d) => d.number).sort((a, b) => a - b)
    if (!deps.length) return null
    const shown = deps.slice(0, BLOCKS_SHOWN).map((n) => `#${n}`).join(', ')
    return `Blocks ${deps.length}: ${shown}${deps.length > BLOCKS_SHOWN ? ` and ${deps.length - BLOCKS_SHOWN} more` : ''}`
  }
  const waitsText = (row: Row) => {
    const open = blockers(row).filter(isOpen)
    return open.length ? `Waits on ${open.map((b) => `#${b.number} (${KIND_LABEL[ticketKind(b)]})`).join(', ')}` : null
  }

  const memo = new Map<number, number>()
  const waveOf = (row: Row, path = new Set<number>()): number => {
    const known = memo.get(row.number)
    if (known) return known
    if (path.has(row.number)) return 1
    path.add(row.number)
    let w = 1
    for (const ref of (row.blocked_by ?? []).filter(refOpen)) {
      const b = find(ref)
      if (!b) w = Math.max(w, 2)
      else if (isOpen(b) && isTicket(b)) w = Math.max(w, 1 + waveOf(b, path))
    }
    path.delete(row.number)
    memo.set(row.number, w)
    return w
  }

  const featureState = (f: Row, slice?: Row[]): FeatureState => {
    const list = slice ?? kids.get(f.number) ?? []
    const open = list.filter(isOpen)
    const tickets = list.filter(isTicket)
    const src = list.length ? open : isOpen(f) ? [f] : []
    const own = new Set([f.number, ...list.map((t) => t.number)])
    const kinds = src.map(kindOf).sort((a, b) => RANK[a] - RANK[b])
    const waits = [...new Map(src.flatMap(blockers).filter((b) => !own.has(b.number)).map((b) => [b.number, b])).values()]
    const frees = [...new Map([f, ...list].flatMap((x) => unblocks.get(x.number) ?? []).filter((x) => !own.has(x.number)).map((x) => [x.number, x])).values()]
    return { kind: kinds[0] ?? 'done', tickets, done: tickets.filter((t) => !isOpen(t)).length, running: tickets.filter(t => isOpen(t) && ticketKind(t) === 'run').length, waits, frees }
  }
  const active = new Set(feed.filter(isOpen).map(msOf))
  const views = milestones.filter((ms) => ms.state === 'open' && active.has(ms.number)).map((ms) => {
    const list = items.filter((row) => msOf(row) === ms.number)
    const feats = heads.filter(isOpen).flatMap((f) => {
      if (!ticketed(f)) return msOf(f) === ms.number ? [{ f, s: featureState(f, []) }] : []
      const here = (kids.get(f.number) ?? []).filter((t) => msOf(t) === ms.number)
      return here.some(isOpen) ? [{ f, s: featureState(f, here) }] : []
    }).sort((a, b) => rank(a.s.kind) - rank(b.s.kind) || a.f.number - b.f.number)
    const gate = new Map<number, Row>()
    for (const row of list.filter(isOpen)) for (const b of blockers(row)) if (msOf(b) !== ms.number) gate.set(b.number, b)
    const mine = list.filter(isTicket)
    const records = rows.filter((row) => isCoordination(row) && msOf(row) === ms.number && ['Task', 'Bug'].includes(row.type?.name ?? ''))
    const open = mine.filter(isOpen)
    const mergedMembers = feed.filter(row => !by.has(row.number) && msOf(row) === ms.number).length
    const closed = ms.tickets ? ms.tickets.closed - records.filter((row) => !isOpen(row)).length : mine.length - open.length
    return {
      milestone: ms, closed, total: ms.tickets ? ms.tickets.open + ms.tickets.closed - records.length - mergedMembers : mine.length, open: tally(mine, ticketKind), features: feats,
      tickets: KINDS.map((kind) => ({ kind, rows: open.filter((t) => ticketKind(t) === kind).sort((a, b) => holds(b.number) - holds(a.number) || byNumber(a, b)) })).filter((g) => g.rows.length),
      loose: open.filter(placementOf).sort(byNumber), groups: groupRows(open, placementOf),
      gates: [...gate.values()].sort((a, b) => holds(b.number) - holds(a.number) || a.number - b.number),
    }
  }).sort((a, b) => +!busy(a) - +!busy(b))

  const graph = (picked: number[]) => {
    const keep = (t: Row) => isTicket(t) && (!picked.length || picked.includes(msOf(t) ?? -1))
    const grid: GridRow[] = heads.filter((f) => kids.has(f.number) && (isOpen(f) || openWork(f))).map((f) => gridRow(f, kids.get(f.number)!.filter(keep), waveOf))
    for (const g of groupRows(tickets.filter((t) => isOpen(t) && keep(t)), placementOf)) grid.push(gridRow(null, g.rows, waveOf, g.placement))
    const msRank = (r: GridRow) => (r.feature ? msOf(r.feature) ?? Math.min(...(kids.get(r.feature.number) ?? []).map((t) => msOf(t) ?? Infinity)) : Infinity)
    const rows = grid.filter((r) => r.cells.size > 0 && (r.left > 0 || picked.length > 0))
      .sort((a, b) => +!a.feature - +!b.feature || msRank(a) - msRank(b) || a.number - b.number)
    return { rows, maxWave: Math.max(1, ...rows.flatMap((r) => [...r.cells.keys()])) }
  }
  const { rows: grid, maxWave } = graph([])

  const open = tickets.filter(isOpen)
  const of = (k: Kind) => open.filter((t) => kindOf(t) === k)
  const step = (t: Row) => trackOf(t)?.findIndex((c) => c !== 'done') ?? -1
  const hasLease = (t: Row) => t.leases.length > 0
  const working = (t: Row) => kindOf(t) !== 'wait' && kindOf(t) !== 'held' && (!!t.round || kindOf(t) === 'run' || (kindOf(t) === 'you' && hasWork(t)))
  const now = [...rows.filter((t) => (isTicket(t) || hasLease(t)) && (hasLease(t) || (isOpen(t) && working(t)))), ...unlisted]
    .sort((a, b) => +!hasLease(a) - +!hasLease(b) || rank(kindOf(a)) - rank(kindOf(b)) || step(b) - step(a) || a.number - b.number)
  const result = live.loop?.result
  const haltOf = (row: Row) => {
    const down = [...new Set(row.leases.map((l) => l.session?.host).filter((h): h is string => !!h && !!result?.hosts_down.includes(h)))]
    return [result?.paused && 'Loop paused', down.length > 0 && `Host ${down.join(', ')} ${down.length === 1 ? 'is' : 'are'} down`].filter(Boolean).join(' · ') || null
  }
  const sections = [...milestones.map((ms) => ({ name: ms.title, number: ms.number as number | null })), { name: 'No milestone', number: null }]
    .map((s) => ({ ...s, rows: now.filter((t) => msOf(t) === s.number) })).filter((s) => s.rows.length)

  return {
    sourceBy: new Map(feed.map(row => [row.number, row])), repository: repo, by, kids, find, placementOf, msOf,
    coordination: rows.filter((t) => isCoordination(t) && isOpen(t)).sort(byNumber), idle: rows.filter((f) => isFeature(f) && isOpen(f) && !openWork(f)).sort(byNumber),
    holds, unblocks, blockers, blocksText, waitsText, featureState, waveOf,
    overall: tally(tickets), project: projectTotals(views, tickets.filter((t) => !milestones.some((ms) => ms.number === msOf(t)))), milestones: views, grid, maxWave, graph, now, sections,
    inFlight: now.filter(hasLease).length, haltOf, waiting: of('wait'),
    ready: of('ready').sort((a, b) => holds(b.number) - holds(a.number) || byNumber(a, b)),
    blocked: of('blk').sort((a, b) => blockers(a).length - blockers(b).length || holds(b.number) - holds(a.number) || byNumber(a, b)),
    held: of('held').sort(byNumber),
    you: of('you').length,
    next: nextUp(rows, repo).next,
  }
}
export type Model = ReturnType<typeof build>

const rank = (k: Kind | 'done') => (k === 'done' ? 9 : RANK[k])

function gridRow(feature: Row | null, list: Row[], waveOf: (row: Row) => number, group: Placement | null = null): GridRow {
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
    feature, group, cells, left: open.length, number: feature?.number ?? Infinity,
    held: (!!feature || !!group?.standalone) && open.length > 0 && open.every((t) => ticketKind(t) === 'held'),
  }
}

