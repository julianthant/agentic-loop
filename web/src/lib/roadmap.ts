import { ago, parkedReason, refState, span, type CustodyResource, type IssueRef, type LoopState } from './panels.ts'
import { awaitsOperator, isMerged, isOpen, personWait, stageOf, type Harness, type Lease, type Milestone, type Ref, type Row } from './model.ts'

export type Kind = 'you' | 'run' | 'blk' | 'wait' | 'held' | 'ready'
export const KINDS: Kind[] = ['you', 'run', 'blk', 'wait', 'held', 'ready']
export const KIND_LABEL: Record<Kind, string> = { you: 'Needs you', run: 'In progress', blk: 'Blocked', wait: 'Waiting', held: 'Held', ready: 'Available' }
const RANK: Record<Kind, number> = { you: 0, run: 1, ready: 2, blk: 3, wait: 4, held: 5 }
export const STAGES = ['Code', 'Task CI', 'Review', 'Merge'] as const
export type Checkpoint = 'pending' | 'active' | 'done' | 'failed'

const refOpen = (ref: Ref) => ref.state.toLowerCase() === 'open'
export const isFeature = (row: Row) => row.type?.name === 'Feature' || row.sub_issues.length > 0
export type LiveLease = Lease & { issue?: number; repository?: string; started_at?: number }
export type Live = { leases?: LiveLease[]; loop?: LoopState | null }
const byUpdate = (row: Row): LiveLease[] => [...row.leases].sort((a, b) => b.updated_at - a.updated_at)
export const newestLease = (row: Row): Lease | undefined => byUpdate(row)[0]
const byNumber = (a: Row, b: Row) => a.number - b.number
const busy = (v: { tickets: { kind: Kind }[] }) => v.tickets.some((g) => g.kind === 'run' || g.kind === 'you')

const shortModel = (model: string, agent: string) =>
  model.replace(new RegExp(`^${agent}-`, 'i'), '').split('-').reduce<string[]>((out, w) => {
    if (/^\d+$/.test(w) && /^[\d.]+$/.test(out[out.length - 1] ?? 'x')) out[out.length - 1] += `.${w}`
    else out.push(/^\d/.test(w) ? w : w[0].toUpperCase() + w.slice(1))
    return out
  }, []).join(' ')

export const STALE_LEASE = 600

export function harnessText(h: Harness | null | undefined, now: number) {
  if (!h) return undefined
  const turn = h.turn
  const deadlines = Object.values(turn?.tools ?? {})
  const exited = h.observed_at != null && now - h.observed_at <= 180 &&
    (['dead', 'exited'].includes(h.liveness ?? '') || ['exited', 'released'].includes(h.terminal_state ?? ''))
  let state = h.liveness === 'live' ? h.activity ?? 'live' : h.liveness ?? 'unknown'
  if (exited) state = 'exited'
  else if (deadlines.length) state = deadlines.some((deadline) => now >= deadline) ? 'tool overdue' : 'in tool call'
  else if (turn) state = turn.phase
  else if (h.waiting) state = 'waiting'
  const last = turn?.at ?? Math.max(h.output_at ?? 0, h.progress_at ?? 0)
  return last ? `${state}, active ${ago(last, now)}` : state
}

export function whoParts(l: LiveLease, now: number, coder = l, queued?: string | null) {
  const [agent = '', model, effort] = (l.session?.route ?? '').split('/')
  const role = l.role[0].toUpperCase() + l.role.slice(1)
  const top = [role, [model && shortModel(model, agent), effort].filter(Boolean).join(' ')].filter(Boolean).join(' · ')
  const age = queued ? queued.charAt(0).toLowerCase() + queued.slice(1) : ago(l.updated_at, now)
  const items = [
    l.session?.account?.replace(new RegExp(`^${agent}-`), ''), l.session?.host,
    l.started_at != null && `${span(now - l.started_at)} on ticket`, age, harnessText(l.harness, now),
    l.same_model_fallback && 'Same-model fallback',
    coder.restarts > 0 && `${coder.restarts} restart${coder.restarts === 1 ? '' : 's'}`,
    !!coder.escalations && `${coder.escalations} escalation${coder.escalations === 1 ? '' : 's'}`,
  ].filter((x): x is string => !!x)
  return { top, items, ageIndex: items.indexOf(age), stale: !queued && now - l.updated_at > STALE_LEASE, route: l.session?.route ?? undefined }
}

export const whoOf = (row: Row, now: number) =>
  byUpdate(row).map((l) => whoParts(l, now, row.leases.find((c) => c.role === 'coder'), row.parked))

const inBatch = (row: Row) => !row.leases.length && !!row.labels?.some((label) => label.name === 'later')
const heldLabel = (row: Row) => (row.batch ? `Held in batch #${row.batch}` : KIND_LABEL.held)
const hasWork = (row: Row) => row.leases.length > 0 || row.card?.status?.name === 'In Progress'
const DEPENDENCY_WAIT = /^waiting on:\s*(?:issue\s*:|ticket\s*:|(?:[\w.-]+\/[\w.-]+)?#\d|https:\/\/github\.com\/)/i
const SEAT_WAIT = /^(?:base conflict:\s*)?(?:waiting (?:on|for)\s*:?\s*(?:an? |the )?(?:free )?(?:coder|reviewer|advisor|seat)\b|(?:waiting:\s*)?no free (?:(?:coder|reviewer|advisor) )?(?:seats?|sessions?)\b)/i
const CUSTODY_WAIT = /^waiting on:\s*custody\b/i

const ISSUE_REF = /([\w.-]+\/[\w.-]+)#(\d+)|github\.com\/([\w.-]+\/[\w.-]+)\/(?:issues|pull)\/(\d+)|(?:issue|ticket)\s*:\s*#?(\d+)|#(\d+)/gi
const refsIn = (text: string): IssueRef[] =>
  [...text.matchAll(ISSUE_REF)].map((m) => ({ repository: m[1] ?? m[3] ?? null, number: Number(m[2] ?? m[4] ?? m[5] ?? m[6]) }))
const refKey = ({ repository, number }: IssueRef) => `${repository?.toLowerCase() ?? ''}#${number}`

function dependencyRefs(text: string | null | undefined, waitsOn?: IssueRef[]) {
  if (waitsOn) return waitsOn
  const clean = text?.replaceAll('`', '').trim() ?? ''
  return DEPENDENCY_WAIT.test(clean) ? refsIn(clean) : []
}

const stepText = (row: Row) => row.card?.step?.text?.trim()
const waitRefs = (row: Row) => {
  const round = row.round
  return [...(round ? dependencyRefs(round.blocked, round.waits_on) : []), ...dependencyRefs(stepText(row))]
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
const liveBlock = (row: Row) => {
  const round = row.round
  return round?.blocked && !ended(row, dependencyRefs(round.blocked, round.waits_on)) ? round.blocked : null
}

function waitingReason(row: Row) {
  if (!isOpen(row) || isMerged(row)) return null
  if (row.parked) return row.parked
  const round = row.round
  const step = stepText(row)
  if (round?.blocked) {
    const reason = round.blocked.replaceAll('`', '').trim()
    const refs = dependencyRefs(round.blocked, round.waits_on)
    return (refs.length > 0 || (!round.waits_on && DEPENDENCY_WAIT.test(reason))) && !ended(row, refs) ||
      SEAT_WAIT.test(reason) || CUSTODY_WAIT.test(reason) ? round.blocked : null
  }
  const stepEnded = endedText(row, step)
  if (step && (!round || round.state === 'coding') &&
      ((DEPENDENCY_WAIT.test(step.replaceAll('`', '')) && !stepEnded) || SEAT_WAIT.test(step) || CUSTODY_WAIT.test(step))) return step
  if (row.leases.length) return null
  const refs = (row.blocked_by ?? []).filter(refOpen)
  if (refs.length) return `Waiting for ${refs.map((ref) => `${ref.repository?.nameWithOwner ?? ''}#${ref.number}`).join(', ')}`
  return !round && !stepEnded && row.card?.stage?.name === 'Waiting' ? step ?? 'Waiting' : null
}

export function kindOf(row: Row): Kind {
  if (isMerged(row) && (row.round || hasWork(row) || row.card?.stage?.name === 'Needs you')) return 'run'
  if (awaitsOperator(row)) return 'you'
  if (row.parked) return 'wait'
  if ((!row.round && stageOf(row) === 'Held') || inBatch(row)) return 'held'
  if (waitingReason(row)) return 'wait'
  if (row.round) return liveBlock(row) ? 'blk' : 'run'
  return row.leases.length ? 'run' : 'ready'
}

export const stepOf = (stage: string) => (/merg/i.test(stage) ? 3 : /review/i.test(stage) ? 2 : /\bci\b/i.test(stage) ? 1 : 0)

const ROUND_LIMIT = 3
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
  const round = row.round
  const card = row.card?.stage?.name
  const step = row.card?.step?.text ?? null
  const counters = round ? `CI ${round.ci_rounds}/${ROUND_LIMIT} · FIX ${round.fix_rounds}/${ROUND_LIMIT}` : null
  if (isMerged(row)) return { label: 'Merged', step: null, counters, blocked: null }
  if (awaitsOperator(row)) return { label: KIND_LABEL.you, step: questionOf(row) ?? (round?.blocked && (round.needs_person || personWait(round.blocked)) ? round.blocked : step), counters, blocked: null }
  const kind = kindOf(row)
  if (kind === 'wait') return { label: KIND_LABEL.wait, step: waitingReason(row), counters, blocked: null }
  if (kind === 'held') return { label: heldLabel(row), step: null, counters, blocked: null }
  const shown = endedText(row, step) ? null : step
  if (!round) return { label: card ?? KIND_LABEL[kind], step: shown, counters: null, blocked: null }
  const coding = round.state === 'coding' && row.leases.some((l) => l.role === 'coder')
  const answered = card === 'Needs you' || personWait(step)
  const blocked = liveBlock(row)
  return {
    label: kind === 'blk' ? KIND_LABEL.blk : ROUND_STAGES[round.state]?.[1] ?? round.state,
    step: coding && !blocked && !answered ? shown : null,
    counters,
    blocked,
  }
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
  const failed = kind === 'you' || kind === 'blk' || round?.state === 'ci_failed'
  return STAGES.map((_, i) => (i < at ? 'done' : i > at || kind === 'wait' || kind === 'held' ? 'pending' : failed ? 'failed' : 'active'))
}

export type Tally = { total: number; done: number; remaining: number } & Record<Kind, number>
export function tally(list: Row[]): Tally {
  const open = list.filter(isOpen)
  const t = { total: list.length, done: list.length - open.length, remaining: open.length } as Tally
  for (const k of KINDS) t[k] = open.filter((row) => kindOf(row) === k).length
  return t
}

export const projectTotals = (views: { closed: number; total: number }[], stray: Row[]) => {
  const total = views.reduce((n, v) => n + v.total, 0) + stray.length
  const done = views.reduce((n, v) => n + v.closed, 0) + stray.filter((t) => !isOpen(t)).length
  return { total, remaining: total - done }
}

const TICKET_TYPES = ['Task', 'Bug']
const SEAT_SHORT = /no free sessions|no configured account|quota|account unavailable/i
type Waiting = { row: Row; reason: string }
const ceilingOf = (row: Row) => (row as Row & { ceiling_files?: string[] }).ceiling_files ?? []
const refName = (ref: Ref, repo: string) => {
  const name = ref.repository?.nameWithOwner ?? ''
  return `${name.toLowerCase() === repo.toLowerCase() ? '' : name}#${ref.number}`
}

function skipReason(row: Row, repo: string) {
  const type = row.type?.name
  if (!type || !TICKET_TYPES.includes(type)) return type ? `A ${type}, not a Task or Bug` : 'No type, not a Task or Bug'
  if (row.labels?.some((label) => label.name === 'later')) return 'Labelled later'
  if (row.card?.stage?.name === 'Needs you') return 'Card is Needs you'
  const status = row.card?.status?.name
  if (status !== 'Todo') return status ? `Card is ${status}, not Todo` : 'No card status, not Todo'
  if (!row.milestone) return 'No milestone'
  const refs = (row.blocked_by ?? []).filter(refOpen)
  return refs.length ? `Blocked by ${refs.map((ref) => refName(ref, repo)).join(', ')}` : null
}

export function nextUp(rows: Row[], repo = '') {
  const open = rows.filter(isOpen).sort(byNumber)
  const busy = new Map<string, number>()
  for (const row of open) if (row.leases.length) for (const file of ceilingOf(row)) busy.set(file, row.number)
  const next: Row[] = [], waiting: Waiting[] = []
  for (const row of open) {
    if (row.leases.length) continue
    const shared = ceilingOf(row).find((file) => busy.has(file))
    const reason = skipReason(row, repo) ?? (shared ? `Shares ${shared} with #${busy.get(shared)}` : null)
    if (reason) {
      if (!row.sub_issues.length) waiting.push({ row, reason })
      continue
    }
    next.push(row)
    for (const file of ceilingOf(row)) busy.set(file, row.number)
  }
  return { next, waiting }
}

export function nextUpNote(next: Row[], loop: LoopState | null, repo: string) {
  if (loop?.result?.paused) return 'The loop is paused, so it starts nothing.'
  if (!next.length) return 'Nothing is ready to start.'
  const seatless = loop?.result?.actions.some((a) => a.repository === repo && a.kind === 'start' && SEAT_SHORT.test(a.state))
  return seatless ? 'No free seat: these start when one frees.' : null
}

export type Cell = { done: number; open: Row[] }
export type GridRow = { feature: Row | null; number: number; cells: Map<number, Cell>; left: number; you: boolean; run: boolean; held: boolean }
export type FeatureState = { kind: Kind | 'done'; tickets: Row[]; done: number; running: number; waits: Row[]; frees: Row[] }

const unlistedRow = (repo: string, number: number, leases: Lease[]): Row => ({
  number, title: `Issue #${number} is not in the issue list`, state: 'open', html_url: `https://github.com/${repo}/issues/${number}`,
  milestone: null, parent: null, sub_issues: [], card: null, leases,
})

export function build(feed: Row[], milestones: Milestone[], repo: string, custody: CustodyResource[] = [], otherProjects: Record<string, Row[]> = {}, live: Live = {}) {
  const leased = new Map<number, LiveLease[]>()
  for (const l of live.leases ?? [])
    if (l.issue != null && (!l.repository || l.repository.toLowerCase() === repo.toLowerCase())) leased.set(l.issue, [...(leased.get(l.issue) ?? []), l])
  const rows = feed.map((row) => {
    const own = live.leases ? { ...row, leases: leased.get(row.number) ?? [] } : row
    const parked = parkedReason(own, feed, custody, repo, otherProjects)
    const refs = waitRefs(own)
    const states = Object.fromEntries(refs.flatMap((ref) => {
      const state = refState(ref, own, feed, repo, otherProjects)
      return state ? [[refKey(ref), state] as const] : []
    }))
    const marked = refs.length ? { ...own, states } : own
    return parked ? { ...marked, parked } : marked
  })
  const listed = new Set(feed.map((row) => row.number))
  const unlisted = [...leased].filter(([n]) => !listed.has(n)).map(([n, leases]) => unlistedRow(repo, n, leases))
  const local = (ref: Ref) => !ref.repository || ref.repository.nameWithOwner.toLowerCase() === repo.toLowerCase()
  const by = new Map(rows.map((row) => [row.number, row]))
  const find = (ref: Ref | null) => (ref && local(ref) ? by.get(ref.number) : undefined)
  const project = (name: string) => name.toLowerCase() === repo.toLowerCase() ? rows
    : Object.entries(otherProjects).find(([key]) => key.toLowerCase() === name.toLowerCase())?.[1] ?? []
  const waited = (row: Row) => waitRefs(row).flatMap((ref) => project(ref.repository ?? repo).filter((r) => r.number === ref.number && isOpen(r)))
  const kids = new Map<number, Row[]>()
  for (const row of rows) {
    const parent = find(row.parent)
    if (parent) kids.set(parent.number, [...(kids.get(parent.number) ?? []), row])
  }
  const ticketed = (row: Row) => row.sub_issues.length > 0
  const items = rows.filter((row) => !ticketed(row))
  const tickets = rows.filter((row) => !isFeature(row))
  const features = rows.filter(isFeature)
  const msOf = (row: Row) => row.milestone?.number ?? null
  const blockers = (row: Row) => [...new Set([...(row.blocked_by ?? []).filter(refOpen).map(find).filter((b): b is Row => !!b), ...waited(row)])]
  const unblocks = new Map<number, Row[]>()
  for (const row of rows) if (isOpen(row)) for (const b of blockers(row)) if (by.get(b.number) === b) unblocks.set(b.number, [...(unblocks.get(b.number) ?? []), row])
  const holds = (n: number) => unblocks.get(n)?.length ?? 0

  const memo = new Map<number, number>()
  const waveOf = (row: Row, path = new Set<number>()): number => {
    const known = memo.get(row.number)
    if (known) return known
    if (path.has(row.number)) return 1
    path.add(row.number)
    let w = 1
    for (const ref of row.blocked_by ?? []) {
      const b = find(ref)
      if (!b) w = Math.max(w, 2)
      else if (!isFeature(b)) w = Math.max(w, 1 + waveOf(b, path))
    }
    path.delete(row.number)
    memo.set(row.number, w)
    return w
  }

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
    const gate = new Map<number, Row>()
    for (const row of list.filter(isOpen)) for (const b of blockers(row)) if (msOf(b) !== ms.number) gate.set(b.number, b)
    const mine = list.filter((row) => !isFeature(row))
    const open = mine.filter(isOpen)
    const closed = ms.tickets ? ms.tickets.closed : mine.length - open.length
    return {
      milestone: ms, closed, total: ms.tickets ? ms.tickets.open + ms.tickets.closed : mine.length, open: tally(mine), features: feats,
      tickets: KINDS.map((kind) => ({ kind, rows: open.filter((t) => kindOf(t) === kind).sort((a, b) => holds(b.number) - holds(a.number) || byNumber(a, b)) })).filter((g) => g.rows.length),
      loose: open.filter((t) => !find(t.parent)).sort(byNumber),
      gates: [...gate.values()].sort((a, b) => holds(b.number) - holds(a.number) || a.number - b.number),
    }
  }).sort((a, b) => +!busy(a) - +!busy(b))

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
  const hasLease = (t: Row) => t.leases.length > 0
  const working = (t: Row) => kindOf(t) !== 'wait' && kindOf(t) !== 'held' && (!!t.round || kindOf(t) === 'run' || (kindOf(t) === 'you' && hasWork(t)))
  const now = [...rows.filter((t) => (!isFeature(t) || hasLease(t)) && (hasLease(t) || (isOpen(t) && working(t)))), ...unlisted]
    .sort((a, b) => +!hasLease(a) - +!hasLease(b) || rank(kindOf(a)) - rank(kindOf(b)) || step(b) - step(a) || a.number - b.number)
  const result = live.loop?.result
  const haltOf = (row: Row) => {
    const down = [...new Set(row.leases.map((l) => l.session?.host).filter((h): h is string => !!h && !!result?.hosts_down.includes(h)))]
    return [result?.paused && 'Loop paused', down.length > 0 && `Host ${down.join(', ')} ${down.length === 1 ? 'is' : 'are'} down`].filter(Boolean).join(' · ') || null
  }
  const queue = nextUp(rows, repo)
  const sections = [...milestones.map((ms) => ({ name: ms.title, number: ms.number as number | null })), { name: 'No milestone', number: null }]
    .map((s) => ({ ...s, rows: now.filter((t) => msOf(t) === s.number) })).filter((s) => s.rows.length)

  return {
    by, kids, find, msOf, holds, unblocks, blockers, featureState, waveOf,
    overall: tally(tickets), project: projectTotals(views, tickets.filter((t) => !milestones.some((ms) => ms.number === msOf(t)))), milestones: views, grid, maxWave, graph, now, sections,
    inFlight: now.filter(hasLease).length, haltOf, waiting: of('wait'),
    ready: of('ready').sort((a, b) => holds(b.number) - holds(a.number) || byNumber(a, b)),
    blocked: of('blk').sort((a, b) => blockers(a).length - blockers(b).length || holds(b.number) - holds(a.number) || byNumber(a, b)),
    held: of('held').sort(byNumber),
    you: of('you').length,
    next: queue.next, nextWaiting: queue.waiting.filter((w) => !now.includes(w.row)),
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

