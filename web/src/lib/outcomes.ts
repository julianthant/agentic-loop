import { span } from './panels.ts'

export type Outcome = {
  issue: number; tier: string | null; kind: string | null; skills: string | null; routes: string[]; route: string
  sessions: number; ci_rounds: number; fix_verdicts: number; reviews: number; started_at: number; closed_at: number; merged: boolean
}
export type OutcomeWindow = 7 | 30
export type OutcomeLine = { tier: string; route: string; closed: number; ci: string; fixes: string; time: string }

const DAY = 86_400
const TIERS = ['normal', 'hard', 'top']
const tierRank = (tier: string) => (TIERS.includes(tier) ? TIERS.indexOf(tier) : TIERS.length)

export function median(values: number[]) {
  const sorted = [...values].sort((a, b) => a - b)
  const middle = Math.floor(sorted.length / 2)
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2
}

const count = (value: number) => (Number.isInteger(value) ? String(value) : value.toFixed(1))

export function outcomeLines(outcomes: Outcome[], days: OutcomeWindow, now: number) {
  const recent = outcomes.filter((outcome) => outcome.closed_at >= now - days * DAY)
  const groups = new Map<string, Outcome[]>()
  for (const outcome of recent) {
    const key = JSON.stringify([outcome.tier ?? 'no tier', outcome.route])
    groups.set(key, [...(groups.get(key) ?? []), outcome])
  }
  const lines: OutcomeLine[] = [...groups].map(([key, group]) => {
    const [tier, route] = JSON.parse(key) as [string, string]
    return {
      tier, route, closed: group.length,
      ci: count(median(group.map((outcome) => outcome.ci_rounds))),
      fixes: count(median(group.map((outcome) => outcome.fix_verdicts))),
      time: span(median(group.map((outcome) => outcome.closed_at - outcome.started_at))),
    }
  })
  lines.sort((a, b) => tierRank(a.tier) - tierRank(b.tier) || a.tier.localeCompare(b.tier) || b.closed - a.closed || a.route.localeCompare(b.route))
  return { closed: recent.length, lines }
}
