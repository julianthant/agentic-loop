// Turns the tracking API's issues and milestones into what the page shows.
import type { AccountsState, LoopState, Mail, Run, Status } from './panels.ts'
export type Ref = { number: number; state: string }
export type Lease = { role: string; stage: string; restarts: number; updated_at: number }
export type Card = { status?: { name: string } | null; stage?: { name: string } | null; step?: { text: string } | null } | null
export type Row = {
  number: number; title: string; state: 'open' | 'closed'; html_url?: string
  milestone: { number: number; title: string } | null
  parent: Ref | null; sub_issues: Ref[]; card: Card; leases: Lease[]; labels?: { name: string }[]
}
export type Milestone = { number: number; title: string; open_issues: number; closed_issues: number }
export type Store = {
  issues: Record<string, Row[]>; milestones: Record<string, Milestone[]>; runs: Record<string, Run[]>
  loop: LoopState | null; accounts: AccountsState | null; status: Status | null; decisions: Mail[] | null
}
export type Ticket = { row: Row; stage: string; step: string | null; lease: { role: string; age: number; restarts: number } | null }
export type Feature = { row: Row; total: number; done: number; elsewhere: number }

export const emptyStore: Store = { issues: {}, milestones: {}, runs: {}, loop: null, accounts: null, status: null, decisions: null }
const byNumber = (a: { number: number }, b: { number: number }) => a.number - b.number
const toList = (data: unknown): Milestone[] => Object.values((data ?? {}) as Record<string, Milestone>).sort(byNumber)

// Applies one stream frame or one initial read; a null body leaves the last good rows in place.
export function apply(store: Store, name: string, repo: string | null, data: unknown, number?: number): Store {
  if (name === 'issues' && repo && Array.isArray(data)) return { ...store, issues: { ...store.issues, [repo]: data as Row[] } }
  if (name === 'milestones' && repo && data) return { ...store, milestones: { ...store.milestones, [repo]: toList(data) } }
  if ((name === 'loop' || name === 'loop_check') && data) return { ...store, loop: data as LoopState }
  // A check frame carries no usage rows, so it merges into what the last full read showed.
  if ((name === 'accounts' || name === 'accounts_check') && data) {
    return { ...store, accounts: { usage: [], last_checked_at: null, ...store.accounts, ...(data as object) } as AccountsState }
  }
  if (name === 'runs' && repo && data) return { ...store, runs: { ...store.runs, [repo]: Object.values(data as Record<string, Run>) } }
  if (name === 'status' && data) return { ...store, status: data as Status }
  if (name === 'decisions' && Array.isArray(data)) return { ...store, decisions: data as Mail[] }
  if (name === 'card' && repo && store.issues[repo]) {
    const rows = store.issues[repo].map((row) => (row.number === number ? { ...row, card: data as Card } : row))
    return { ...store, issues: { ...store.issues, [repo]: rows } }
  }
  return store
}

// The loop never starts a Todo ticket labelled later or whose card says Needs you; the page calls it Held.
const held = (row: Row) =>
  row.card?.status?.name === 'Todo' && (row.card.stage?.name === 'Needs you' || !!row.labels?.some((label) => label.name === 'later'))
export const stageOf = (row: Row) => (held(row) ? 'Held' : row.card ? row.card.stage?.name ?? row.card.status?.name ?? 'No status' : 'No card')
export const isOpen = (row: Row) => row.state === 'open'
export const remaining = (rows: Row[]) => rows.filter(isOpen).length
// An open issue with no card or no milestone is invisible to the loop; the count should be zero.
export const strays = (rows: Row[]) => rows.filter((row) => isOpen(row) && (!row.card || !row.milestone))

export function ticketOf(row: Row, now: number): Ticket {
  const lease = [...row.leases].sort((a, b) => b.updated_at - a.updated_at)[0]
  return {
    row, stage: stageOf(row), step: row.card?.step?.text ?? null,
    lease: lease ? { role: lease.role, age: Math.max(0, Math.round(now - lease.updated_at)), restarts: lease.restarts } : null,
  }
}

// Header counts are GitHub's own milestone counts, so a milestone over 100 issues needs no paging here.
// A feature row counts only the sub-issues that sit in this milestone and notes the rest.
export function milestoneViews(rows: Row[], milestones: Milestone[], now: number) {
  const known = new Map(rows.map((row) => [row.number, row]))
  return milestones.map((ms) => {
    const inMs = rows.filter((row) => row.milestone?.number === ms.number)
    const features: Feature[] = rows.filter((row) => row.sub_issues.length > 0).flatMap((row) => {
      const subs = row.sub_issues.map((ref) => known.get(ref.number))
      const here = subs.filter((sub): sub is Row => sub?.milestone?.number === ms.number)
      if (!here.length) return []
      return [{ row, total: here.length, done: here.filter((sub) => !isOpen(sub)).length, elsewhere: row.sub_issues.length - here.length }]
    })
    return {
      milestone: ms, closed: ms.closed_issues, total: ms.open_issues + ms.closed_issues, remaining: ms.open_issues,
      features, tickets: inMs.filter((row) => row.sub_issues.length === 0).map((row) => ticketOf(row, now)),
    }
  })
}
