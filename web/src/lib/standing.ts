import type { Row } from './model.ts'
import type { CustodyResource, LoopResult } from './panels.ts'

const CUSTODY_WAIT = /^waiting on:\s*custody\b/i
const QUEUE = /\bqueued?\b/i

export function queuedText(row: Row, resources: CustodyResource[]) {
  const resource = resources.find((r) => r.queue.some((entry) => entry.issue === row.number))
  if (!resource) return null
  const holder = resource.holder
  const behind = !holder ? null : holder.issue === null ? 'the operator' : `#${holder.issue}`
  return behind ? `Queued behind ${behind} for ${resource.resource}` : `Queued for ${resource.resource}`
}

const staleQueue = (row: Row, text: string) =>
  !!row.holds && (isCustodyWait(text) || (text.includes(row.holds) && QUEUE.test(text)))

export const isCustodyWait = (text: string) => CUSTODY_WAIT.test(text.replaceAll('`', '').trim())
export const custodyWait = (row: Row, text: string) => isCustodyWait(text) && !row.holds

export const stepNow = (row: Row, step: string | null | undefined) =>
  step && row.holds && staleQueue(row, step) ? `Holds ${row.holds}` : step ?? null

const PLAIN: [RegExp, string][] = [
  [/^project stopped$/i, 'Project is stopped'],
  [/^project execution paused or ticket on hold$/i, 'Project is paused or the ticket is on hold'],
  [/^project execution or ticket selection changed$/i, 'Project execution or ticket selection changed'],
  [/^project ticket limit$/i, 'Project is at its ticket limit'],
  [/^host (?:down|unavailable)$/i, 'Host is down'],
  [/^host quiet for a custody grant$/i, 'Host is held for a custody grant'],
  [/^the top tier only advises\b/i, 'The top tier only advises, so no coder starts on it'],
  [/^unknown tier\b/i, ''],
]

function plainWait(state: string) {
  const said = /^(waiting|needs a decision):\s*([\s\S]+)$/i.exec(state.trim())
  if (!said) return null
  const reason = said[2].trim()
  if (said[1].toLowerCase() !== 'waiting') return `Needs a decision: ${reason}`
  const known = PLAIN.find(([pattern]) => pattern.test(reason))
  if (known) return known[1] || reason.charAt(0).toUpperCase() + reason.slice(1)
  return `No free seat\n\n${reason}`
}

export function notStarted(row: Row, result: LoopResult | null | undefined, repo: string) {
  if (row.leases.length || row.round || row.state !== 'open') return null
  if (result?.paused) return 'Loop paused'
  const problem = row.start_problem?.trim().replace(/\.$/, '')
  if (problem) return problem
  const start = result?.actions.find((a) => a.kind === 'start' && a.issue === row.number && a.repository.toLowerCase() === repo.toLowerCase())
  return start ? plainWait(start.state) : null
}

export function withStanding(row: Row, resources: CustodyResource[], result: LoopResult | null | undefined, repo: string, ready: (row: Row) => boolean): Row {
  const holds = resources.find((r) => r.holder?.issue === row.number)?.resource
  const marked = holds ? { ...row, holds } : row
  const why = ready(marked) && notStarted(marked, result, repo)
  return why ? { ...marked, not_started: why } : marked
}
