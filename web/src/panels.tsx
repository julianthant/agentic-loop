import { Gauge, OctagonX, RefreshCw } from 'lucide-react'
import type { ReactNode } from 'react'
import { Heading, cn } from './components/ui.tsx'
import { loopHealth, redRuns, thresholds, until, type AccountsState, type LoopState, type ProjectInfo, type Run } from './lib/panels.ts'

const card = 'min-w-0 rounded-xl border bg-card p-5'
const muted = 'text-xs text-muted-foreground'
const headerButton = 'inline-flex items-center gap-1.5 rounded-lg border bg-card px-3 py-1.5 text-[13px] font-medium transition-colors hover:bg-accent disabled:text-muted-foreground'

// Every panel shows one of: loading, error (with any last good data kept), empty, or its content.
function Panel({ title, aside, error, loading, empty, children }: {
  title: string; aside?: ReactNode; error?: string; loading: boolean; empty?: string; children: ReactNode
}) {
  return (
    <section aria-label={title} className={card}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5"><Heading>{title}</Heading><span className="ml-auto flex items-center gap-3 text-sm">{aside}</span></div>
      {error && <p role="alert" className="mt-3 rounded-md border border-you/50 bg-you-bg/40 p-2 text-sm">Could not update. {error}</p>}
      {loading && !error ? <p role="status" className="mt-3 text-sm text-muted-foreground">Loading…</p>
        : empty ? <p className="mt-3 text-sm text-muted-foreground">{empty}</p> : <div className="mt-3">{children}</div>}
    </section>
  )
}

// The loop as one header button: it runs a check now, and it says so only when the loop is down or paused.
export function LoopButton({ loop, error, now, onCheck }: { loop: LoopState | null; error?: string; now: number; onCheck: () => void }) {
  const health = loopHealth(loop, now)
  const result = loop?.result
  const trouble = error ? `Loop check failed: ${error}` : !loop ? null : !health.up ? `Loop down · ${health.why}` : result?.paused ? 'Loop paused' : null
  const state = !loop ? 'loading' : trouble ?? `running, next check ${until(result?.next_check_at, now)}`
  return (
    <span className="inline-flex items-center gap-2">
      {trouble && <span role="status" className="text-xs font-medium text-you">{trouble}</span>}
      <button type="button" disabled={!loop || loop.pending} onClick={onCheck} aria-label={`Check the loop now (${state})`} className={headerButton}>
        <RefreshCw aria-hidden className={cn('size-3.5', loop?.pending && 'animate-spin')} />{loop?.pending ? 'Checking…' : 'Check loop'}
      </button>
    </span>
  )
}

// Accounts as one header button that asks for a fresh usage read; it speaks up only when that fails.
export function AccountsButton({ accounts, error, onCheck }: { accounts: AccountsState | null; error?: string; onCheck: () => void }) {
  return (
    <span className="inline-flex items-center gap-2">
      {error && <span role="status" className="text-xs font-medium text-you">Accounts check failed: {error}</span>}
      <button type="button" disabled={!accounts || accounts.pending} onClick={onCheck} className={headerButton}>
        <RefreshCw aria-hidden className={cn('size-3.5', accounts?.pending && 'animate-spin')} />{accounts?.pending ? 'Refreshing…' : 'Refresh accounts'}
      </button>
    </span>
  )
}

export function CiPanel({ runs, info, error }: { runs: Run[] | undefined; info: ProjectInfo | undefined; error?: string }) {
  const red = redRuns(runs ?? [], info)
  if (!error && runs && red.length === 0) return null
  return (
    <Panel title="Staging and production CI" error={error} loading={!runs} >
      <ul className="text-sm">
        {red.map(({ branch, run }) => (
          <li key={branch} className="py-1"><b className="inline-flex items-center gap-1 text-you"><OctagonX aria-hidden className="size-4" />Red</b> {branch}: {run.html_url ? <a className="underline-offset-2 hover:underline" href={run.html_url}>{run.name}</a> : run.name} <span className={muted}>until a green run follows</span></li>
        ))}
      </ul>
    </Panel>
  )
}

// Accounts over their one-session threshold and the sessions the loop is moving off them; hidden when none.
export function ThresholdPanel({ loop }: { loop: LoopState | null }) {
  const over = thresholds(loop?.result)
  if (over.length === 0) return null
  return (
    <Panel title="Accounts over their usage threshold" loading={false}>
      <ul className="grid gap-1 text-sm">
        {over.map((o) => (
          <li key={`${o.agent}/${o.account}`}>
            <b className="inline-flex items-center gap-1 text-you"><Gauge aria-hidden className="size-4" />{o.account}</b> <span className={muted}>{o.agent} · {o.reason} · one session</span>
            {o.moves.length > 0 && (
              <ul className="ml-5 list-disc">
                {o.moves.map((m) => <li key={`${m.repository}#${m.issue}/${m.role}`}>{m.repository}#{m.issue} {m.role}: {m.state.startsWith('resting') ? 'resting until a seat frees' : 'moving to another seat'}</li>)}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </Panel>
  )
}

export const nextRead = (next: number | null | undefined, now: number) => `Next GitHub read ${until(next, now)}`
