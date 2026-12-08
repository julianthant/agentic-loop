import { OctagonX } from 'lucide-react'
import type { healthOf } from '../lib/health.ts'
import { Mark, Panel } from './ui.tsx'

type Health = NonNullable<ReturnType<typeof healthOf>>

const STATES = {
  pass: { label: 'Passed', tone: 'text-done', mark: <Mark kind="done" /> },
  fail: { label: 'Failed', tone: 'text-you', mark: <OctagonX aria-hidden className="size-4" /> },
  running: { label: 'Running', tone: 'text-run', mark: <Mark kind="run" /> },
  'not run': { label: 'Not run', tone: 'text-muted-foreground', mark: <Mark kind="held" /> },
}

export function HealthPanel({ repo, health, error }: { repo: string; health: Health | null; error?: string }) {
  if (!error && !health) return null
  const state = health?.state ? STATES[health.state] : null
  return (
    <Panel id="h-health" title="Development health" meta="Full suite">
      <div className="grid min-w-0 gap-1.5 text-sm break-words">
        {error && <p role="alert" className="text-you">Could not load development health. {error}</p>}
        {health?.breaker && (
          <p className="rounded-md border border-you/50 bg-you-bg/40 p-2"><b className="text-you">Circuit breaker tripped.</b> {health.breaker}</p>
        )}
        {health && state && (
          <p className="flex flex-wrap items-center gap-x-2">
            <b className={`inline-flex items-center gap-1.5 ${state.tone}`}>{state.mark}{state.label}</b>
            {health.sha && <a className="font-mono hover:underline" href={`https://github.com/${repo}/commit/${health.sha}`}>{health.sha.slice(0, 7)}</a>}
            <span className="text-muted-foreground tabular-nums">{health.when}</span>
          </p>
        )}
        {health?.reason && <p className="text-muted-foreground">{health.reason}</p>}
        {health && health.red !== null && (
          <p className="flex flex-wrap gap-x-2">
            <span>{health.red} red {health.red === 1 ? 'file' : 'files'}</span>
            {health.tickets.map((n) => <a key={n} className="underline underline-offset-2" href={`https://github.com/${repo}/issues/${n}`}>#{n}</a>)}
          </p>
        )}
      </div>
    </Panel>
  )
}
