import { OctagonX, RefreshCw } from 'lucide-react'
import type { ReactNode } from 'react'
import { Heading, Panel as Frame, cn } from './components/ui.tsx'
import { actionLine, loopMeta, loopNotes, loopHealth, redRuns, until, type LoopState, type ProjectInfo, type Run } from './lib/panels.ts'

const card = 'min-w-0 rounded-xl border bg-card p-5'
const muted = 'text-xs text-muted-foreground'
export const headerButton = 'inline-flex items-center gap-1.5 rounded-lg border bg-card px-3 py-1.5 text-[13px] font-medium transition-colors hover:bg-accent disabled:text-muted-foreground'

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

export const nextRead = (next: number | null | undefined, now: number) => `Next GitHub read ${until(next, now)}`

export function LoopPanel({ loop, error, now }: { loop: LoopState | null; error?: string; now: number }) {
  const result = loop?.result
  const notes = result ? loopNotes(result) : []
  return (
    <Frame id="h-loop" title="Loop" meta={loopMeta(loop, now)}>
      {error ? <p role="alert" className="text-sm text-you">Could not load the loop.</p>
        : !result ? <p role={loop ? undefined : 'status'} className="text-sm text-muted-foreground">{loop ? 'No check has run yet.' : 'Loading the loop…'}</p>
        : (
          <div className="grid gap-2 text-sm">
            {result.actions.length ? (
              <ul className="grid gap-1">
                {result.actions.map(actionLine).map((a) => (
                  <li key={a.key} className="flex flex-wrap gap-x-2">
                    <a className="hover:underline" href={a.href}>{a.label}</a>
                    <b className="font-medium">{a.kind}</b>
                    {a.account && <span className="text-muted-foreground">{a.account}</span>}
                    <span className="text-muted-foreground">{a.state}</span>
                  </li>
                ))}
              </ul>
            ) : <p className="text-muted-foreground">No actions on the last check</p>}
            {notes.map((note) => <p key={note} className={muted}>{note}</p>)}
          </div>
        )}
    </Frame>
  )
}
