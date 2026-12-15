import { useEffect, useMemo, useState } from 'react'
import { CustodyPanel } from './components/custody.tsx'
import { HealthChip } from './components/health.tsx'
import { OutcomesPanel } from './components/outcomes.tsx'
import { StatusStrip, NeedsYou } from './components/active.tsx'
import { ActiveTable, Milestones, RoadmapGrid } from './components/board.tsx'
import { Region, card, cn } from './components/ui.tsx'
import { activeView } from './lib/active.ts'
import { openingProject } from './lib/model.ts'
import { chipOf, healthOf } from './lib/health.ts'
import { build } from './lib/roadmap.ts'
import { useFeed } from './lib/use-data.ts'
import { custodyLines, liveLabel, staleNotes, withSignals } from './lib/panels.ts'
import { CiPanel, LoopButton, nextRead } from './panels.tsx'
import { UsageButton } from './usage.tsx'

const PICK = 'roadmap.project'
const JUMPS = [
  { href: '#h-active', label: 'Active' },
  { href: '#h-road', label: 'Roadmap' },
  { href: '#h-ms', label: 'Milestones' },
  { href: '#h-outcomes', label: 'Outcomes' },
]
export default function App() {
  const { projects, info, store, leases, live, error, errors, samples, check } = useFeed()
  const [picked, setPicked] = useState<string | null>(() => localStorage.getItem(PICK))
  const pick = (name: string) => {
    localStorage.setItem(PICK, name)
    setPicked(name)
  }
  const [now, setNow] = useState(Date.now() / 1000)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), 1_000)
    return () => clearInterval(timer)
  }, [])
  const repo = useMemo(() => openingProject(projects, picked, store.issues), [projects, picked, store.issues])
  const loopResult = store.loop?.result
  const rows = useMemo(() => (repo && store.issues[repo] ? withSignals(store.issues[repo], loopResult, repo) : null), [repo, store.issues, loopResult])
  const stale = repo ? staleNotes(samples[repo], store.status, repo, now) : []
  const feedState = liveLabel(live, stale)
  const milestones = (repo && store.milestones[repo]) || null
  const custody = repo ? store.custody[repo] : undefined
  const leased = repo ? leases[repo] : undefined
  const m = useMemo(() => (repo && rows ? build(rows, milestones ?? [], repo, custody, store.issues, { leases: leased, loop: store.loop }) : null),
    [repo, rows, milestones, custody, store.issues, leased, store.loop])

  const view = useMemo(() => (m && repo ? activeView([...m.by.values()], repo) : null), [m, repo])
  return (
    <main className="mx-auto grid max-w-[1440px] grid-cols-[minmax(0,1fr)] gap-4 px-4 pt-6 pb-12 sm:px-6">
      <header className="grid gap-3.5">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
          <h1 className="text-[22px] font-bold tracking-[-0.015em]">Roadmap</h1>
          <nav aria-label="Projects" className="flex flex-wrap gap-1 rounded-xl border bg-card p-1">
            {projects.map((name) => (
              <button key={name} type="button" aria-pressed={name === repo} aria-label={name} onClick={() => pick(name)}
                className={cn('rounded-lg px-3.5 py-1.5 text-sm font-medium transition-colors', name === repo ? 'bg-accent text-foreground shadow-[0_1px_2px_rgb(0_0_0/0.4)]' : 'text-muted-foreground hover:bg-accent/50 hover:text-foreground')}>
                {name.split('/').pop()}
              </button>
            ))}
          </nav>
          <div className="ml-auto flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
            <span>{nextRead(repo ? store.status?.next_poll_at?.[repo] : null, now)}</span>
            <span role="status" title={stale.join('\n') || undefined} className={cn('inline-flex items-center gap-1.5', !feedState.healthy && 'text-you')}>
              <span aria-hidden className={cn('size-2 rounded-full', feedState.healthy ? 'bg-done' : 'border border-you')} />{feedState.label}
            </span>
            {stale.map((note) => <span key={note} className="font-medium text-you">{note}</span>)}
            {repo && <HealthChip repo={repo} chip={chipOf(healthOf(store.runner[repo], now), errors.runner)} />}
            <LoopButton loop={store.loop} error={errors.loop} now={now} onCheck={() => void check('loop')} />
            <UsageButton accounts={store.accounts} loop={store.loop} now={now} />
          </div>
        </div>
        {m && view && <StatusStrip m={m} view={view} />}
      </header>
      {error && <p role="alert" className="rounded-xl border border-you/50 bg-you-bg/30 p-4 text-sm">Could not load the roadmap. {error}</p>}
      {!repo && !error && <p role="status" className="text-sm text-muted-foreground">Loading the roadmap…</p>}
      {repo && !m && <p role={errors.issues ? 'alert' : 'status'} className="text-sm text-muted-foreground">{errors.issues ? `Could not load issues. ${errors.issues}` : 'Loading issues…'}</p>}
      {repo && (
        <>
          <CiPanel runs={store.runs[repo]} info={info[repo]} error={errors.runs} />
          <CustodyPanel repo={repo} lines={custodyLines(store.custody[repo], rows ?? [], now)} error={errors.custody} />
          <nav aria-label="Sections" className="sticky top-0 z-20 -mx-4 flex flex-wrap gap-x-1 border-b bg-background px-4 py-1.5 sm:-mx-6 sm:px-6">
            {JUMPS.map((jump) => (
              <a key={jump.href} href={jump.href} className="rounded-md px-2.5 py-1.5 text-[13px] font-medium text-muted-foreground transition-colors hover:bg-accent/50 hover:text-foreground">{jump.label}</a>
            ))}
          </nav>
          <div className="mt-2 grid grid-cols-[minmax(0,1fr)] gap-10">
            {m && view && (
              <>
                <Region id="h-active" title="Active" meta="A live coder or reviewer, or CI, review or landing in flight, by milestone in queue order">
                  <NeedsYou m={m} view={view} />
                  <div className={card}><ActiveTable m={m} sections={view.groups} /></div>
                </Region>
                <Region id="h-road" title="Roadmap" meta="Select a square or a Feature for details">
                  <div className={card}><RoadmapGrid m={m} /></div>
                </Region>
                <Region id="h-ms" title="Milestones" meta="Closed of total tickets and open work by state"><Milestones m={m} /></Region>
              </>
            )}
            <OutcomesPanel outcomes={store.outcomes[repo]} error={errors.outcomes} now={now} />
          </div>
        </>
      )}
    </main>
  )
}
