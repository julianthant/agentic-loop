import type { RunnerReport } from './health.ts'
import { mergeEvents, type AccountsState, type CustodyResource, type LoopState, type Mail, type Run, type SessionEvent, type Status } from './panels.ts'
export type Ref = { number: number; state: string; repository?: { nameWithOwner: string } }
export type Session = { host?: string | null; route?: string | null; account?: string | null }
export type Harness = {
  liveness?: string | null; terminal_state?: string | null; activity?: string | null; observed_at?: number | null;
  waiting?: boolean; output_at?: number | null; progress_at?: number | null;
  turn?: { phase: 'generating' | 'idle'; at: number; tools: Record<string, number> };
}
export type Lease = { role: string; stage: string; restarts: number; escalations?: number; updated_at: number; session?: Session | null; harness?: Harness | null; same_model_fallback?: boolean }
export type Pull = { number: number; title?: string; html_url?: string; url?: string; draft?: boolean; merged_at?: string | null; state?: string }
export type Card = { status?: { name: string } | null; stage?: { name: string } | null; step?: { text: string } | null } | null
export type Round = { state: string; ci_rounds: number; fix_rounds: number; blocked: string | null; asking?: boolean; hold?: 'operator' | 'question' | null; waits_on?: { repository: string; number: number }[]; needs_person?: boolean }
export type Waiting = { questions: { id: string; text: string | null }[]; question_hold: boolean }
export type Row = {
  number: number; title: string; state: 'open' | 'closed'; html_url?: string
  milestone: { number: number; title: string } | null
  parent: Ref | null; sub_issues: Ref[]; card: Card; leases: Lease[]; labels?: { name: string }[]
  type?: { name: string } | null; blocked_by?: Ref[]; pull_request?: Pull | null; updated_at?: string; round?: Round | null; waiting?: Waiting | null
}
export type Milestone = { number: number; title: string; open_issues: number; closed_issues: number; tickets?: { open: number; closed: number } }
export type TestSlots = {
  capacity: number; holders: { repository: string; issue: number; taken_at: number }[]
}
export type Store = {
  issues: Record<string, Row[]>; milestones: Record<string, Milestone[]>; runs: Record<string, Run[]>
  events: Record<string, SessionEvent[]>; custody: Record<string, CustodyResource[]>; runner: Record<string, RunnerReport>
  loop: LoopState | null; accounts: AccountsState | null; status: Status | null; decisions: Mail[] | null; testSlots: TestSlots | null
}
export type Ticket = { row: Row; stage: string; step: string | null; lease: { role: string; age: number; restarts: number } | null }

export const emptyStore: Store = { issues: {}, milestones: {}, runs: {}, events: {}, custody: {}, runner: {}, loop: null, accounts: null, status: null, decisions: null, testSlots: null }
const byNumber = (a: { number: number }, b: { number: number }) => a.number - b.number
const toList = (data: unknown): Milestone[] => Object.values((data ?? {}) as Record<string, Milestone>).sort(byNumber)

export function apply(store: Store, name: string, repo: string | null, data: unknown, number?: number): Store {
  if (name === 'issues' && repo && Array.isArray(data)) return { ...store, issues: { ...store.issues, [repo]: data as Row[] } }
  if (name === 'milestones' && repo && data) return { ...store, milestones: { ...store.milestones, [repo]: toList(data) } }
  if ((name === 'loop' || name === 'loop_check') && data) return { ...store, loop: data as LoopState }
  if (name === 'accounts' && data) return { ...store, accounts: data as AccountsState }
  if (name === 'runs' && repo && data) return { ...store, runs: { ...store.runs, [repo]: Object.values(data as Record<string, Run>) } }
  if ((name === 'events' || name === 'event') && repo && data) {
    const incoming = (Array.isArray(data) ? data : [data]) as SessionEvent[]
    return { ...store, events: { ...store.events, [repo]: mergeEvents(store.events[repo] ?? [], incoming) } }
  }
  if (name === 'custody' && repo && data) {
    const resources = (data as { resources?: unknown }).resources
    if (Array.isArray(resources)) return { ...store, custody: { ...store.custody, [repo]: resources as CustodyResource[] } }
  }
  if (name === 'runner' && repo && data) return { ...store, runner: { ...store.runner, [repo]: data as RunnerReport } }
  if (name === 'status' && data) return { ...store, status: data as Status }
  if (name === 'test-slots' && data) return { ...store, testSlots: data as TestSlots }
  if (name === 'decisions' && Array.isArray(data)) return { ...store, decisions: data as Mail[] }
  if (name === 'card' && repo && store.issues[repo]) {
    const rows = store.issues[repo].map((row) => (row.number === number ? { ...row, card: data as Card } : row))
    return { ...store, issues: { ...store.issues, [repo]: rows } }
  }
  return store
}

const held = (row: Row) =>
  row.card?.status?.name === 'Todo' && (row.card.stage?.name === 'Needs you' || !!row.labels?.some((label) => label.name === 'later'))
export const stageOf = (row: Row) => (held(row) ? 'Held' : row.card ? row.card.stage?.name ?? row.card.status?.name ?? 'No status' : 'No card')
export const isOpen = (row: Row) => row.state === 'open'
export const isMerged = (row: Row) => !!row.pull_request?.merged_at || row.pull_request?.state === 'MERGED'
export const awaitsOperator = (row: Row) => {
  if (isMerged(row)) return false
  const card = row.card?.stage?.name === 'Needs you'
  return row.round ? !!row.round.asking || (card && row.round.hold !== 'question') : card
}
export const remaining = (rows: Row[]) => rows.filter(isOpen).length
export const strays = (rows: Row[]) => rows.filter((row) => isOpen(row) && (!row.card || !row.milestone))

export function ticketOf(row: Row, now: number): Ticket {
  const lease = [...row.leases].sort((a, b) => b.updated_at - a.updated_at)[0]
  return {
    row, stage: stageOf(row), step: row.card?.step?.text ?? null,
    lease: lease ? { role: lease.role, age: Math.max(0, Math.round(now - lease.updated_at)), restarts: lease.restarts } : null,
  }
}
