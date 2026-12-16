import { clock, staleNotes, staleSources, type SampleMeta, type Status } from './panels.ts'

export { clock }
export type UpdateNotice = { text: string; notes: string[] }

const FETCHED: Record<string, string> = { issues: 'Issues', milestones: 'Milestones', leases: 'Worker leases', status: 'Update status' }

function failedReads(errors: Record<string, string>, repo: string) {
  return Object.entries(FETCHED).flatMap(([name, label]) => {
    const error = errors[name]
    if (!error) return []
    const other = /[?&]repo=([^\s&]+)/.exec(error)?.[1]
    if (other && other !== encodeURIComponent(repo)) return []
    return [`${label} could not load · ${error.replace(/^\S*\?\S*\s+/, '')}`]
  })
}

export function updateNotice(samples: Record<string, SampleMeta> | undefined, status: Status | null, errors: Record<string, string>, repo: string, now: number): UpdateNotice | null {
  const sources = staleSources(samples, status, repo)
  const failed = failedReads(errors, repo)
  const notes = [...staleNotes(samples, status, repo, now), ...failed]
  if (!notes.length) return null
  if (!sources.length) return { text: 'Some updates could not load', notes }
  const reads = sources.map(({ meta }) => meta.last_good_at)
  const known = reads.filter((at): at is number => at != null)
  const limits = sources.flatMap(({ meta }) => [...(meta.error ?? '').matchAll(/retry_at=(\d+)/g)].map((found) => Number(found[1])))
  const next = status?.next_poll_at?.[repo]
  const retry = next == null && !limits.length ? null : Math.max(next ?? 0, ...limits)
  return {
    text: [
      sources.some(({ meta }) => meta.stale) ? 'GitHub data is out of date' : 'GitHub updates are failing',
      known.length < reads.length ? 'last read unknown' : `last read ${clock(Math.min(...known), now)}`,
      retry != null && (retry > now ? `retries ${clock(retry, now)}` : 'retrying now'),
    ].filter(Boolean).join(' · '),
    notes,
  }
}
