import { OctagonX, RefreshCw } from 'lucide-react'
import type { ReactNode } from 'react'
import { Heading, Pop, cn } from './components/ui.tsx'
import { liveLabel, loopTrouble, redRuns, until, type LoopState, type ProjectInfo, type Run } from './lib/panels.ts'
import type { UpdateNotice } from './lib/updates.ts'
import { RETURN_FOCUS_ID } from './components/toast.tsx'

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
  const trouble = loopTrouble(loop, error, now)
  const state = trouble.length ? trouble.join('; ') : !loop ? 'loading' : `running, next check ${until(loop.result?.next_check_at, now)}`
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      {trouble.length > 0 && (
        <span role="status" className="inline-flex flex-wrap gap-x-2 text-xs font-medium text-you">
          {trouble.map((note) => <span key={note}>{note}</span>)}
        </span>
      )}
      <button id={RETURN_FOCUS_ID} type="button" disabled={!loop || loop.pending} onClick={onCheck} aria-label={`Check the loop now (${state})`} className={headerButton}>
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

export function UpdateStatus({ live, notice, next, now }: { live: boolean; notice: UpdateNotice | null; next: number | null | undefined; now: number }) {
  const { healthy, label } = liveLabel(live, notice?.notes ?? [])
  return (
    <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-1">
      <span role="status" className={cn('inline-flex items-center gap-1.5', !healthy && 'text-you')}>
        <span aria-hidden className={cn('size-2 shrink-0 rounded-full', healthy ? 'bg-done' : 'border border-you')} />
        {live && notice ? notice.text : [label, notice?.text].filter(Boolean).join(' · ')}
      </span>
      {notice ? (
        <Pop narrow label="Update sources" trigger={<button type="button" className="rounded-sm font-medium text-foreground underline decoration-faint hover:decoration-foreground pointer-coarse:min-h-11">Sources</button>}>
          <Heading sub>Update sources</Heading>
          <ul className="grid gap-2 leading-5">{notice.notes.map((note) => <li key={note} className="[overflow-wrap:anywhere]">{note}</li>)}</ul>
        </Pop>
      ) : live && next != null && <span>Next GitHub read {until(next, now)}</span>}
    </span>
  )
}
