import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { CustodyPanel } from './components/custody.tsx'
import { HealthChip } from './components/health.tsx'
import { OutcomesPanel } from './components/outcomes.tsx'
import { Milestones, NextUp, NowTable, RoadmapGrid } from './components/board.tsx'
import { Heading, Mark, Panel, Tabs, cn } from './components/ui.tsx'
import { openingProject, remaining } from './lib/model.ts'
import { chipOf, healthOf } from './lib/health.ts'
import { build, type Model } from './lib/roadmap.ts'
import { nextUpNote } from './lib/next-up.ts'
import { useFeed } from './lib/use-data.ts'
import { custodyLines, liveLabel, staleNotes, withSignals } from './lib/panels.ts'
import { CiPanel, LoopButton, nextRead } from './panels.tsx'
import { UsageButton } from './usage.tsx'

function Counts({ m, open }: { m: Model; open: number }) {
  const stat = (mark: ReactNode, n: number, label: string, warn = false) => (
    <li className={cn('flex items-center gap-2 px-4 py-2.5', warn && n > 0 && 'text-you')}>
      {mark}<b className="text-lg font-bold tabular-nums">{n}</b><span className="text-[13px] text-muted-foreground">{label}</span>
    </li>
  )
  return (
    <ul aria-label="Counts" className="grid grid-cols-2 rounded-xl border bg-card sm:flex sm:flex-wrap sm:divide-x">
      {stat(<Mark kind="run" />, m.inFlight, 'in flight')}
      {stat(<Mark kind="you" />, m.you, 'need you', true)}
      {stat(<Mark kind="blk" />, m.blocked.length, 'blocked')}
      {stat(<Mark kind="wait" />, m.waiting.length, 'waiting')}
      {stat(<Mark kind="ready" />, m.next.length, 'next up')}
      {stat(<Mark kind="held" />, m.held.length, 'held')}
      {stat(null, m.project.total, 'tickets')}
      {stat(<Mark kind="done" />, m.project.remaining, 'remaining')}
      {stat(null, open, 'open issues')}
    </ul>
  )
}

const PICK = 'roadmap.project'
const WIDE = '(min-width: 64rem)'
function useWide() {
  const [wide, setWide] = useState(() => matchMedia(WIDE).matches)
  useEffect(() => {
    const query = matchMedia(WIDE)
    const change = () => setWide(query.matches)
    query.addEventListener('change', change)
    return () => query.removeEventListener('change', change)
  }, [])
  return wide
}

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
  const wide = useWide()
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

  const nowPanel = m && <Panel id="h-now" title="Now" meta={`${m.inFlight} in flight`}><NowTable m={m} /></Panel>
  const next = m && repo && (
    <Panel id="h-next" title="Next up" meta="What the loop starts next, in its order"><NextUp m={m} note={nextUpNote(m.next, store.loop, repo)} /></Panel>
  )
  const road = m && (
    <Panel id="h-road" title="Roadmap" meta="Select a square or a Feature for details">
      <RoadmapGrid m={m} />
    </Panel>
  )
  const ms = m && <section aria-labelledby="h-ms" className="grid gap-3"><Heading id="h-ms">Milestones</Heading><Milestones m={m} /></section>
  const outcomes = repo && <OutcomesPanel outcomes={store.outcomes[repo]} error={errors.outcomes} now={now} />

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
        {m && <Counts m={m} open={remaining(rows ?? [])} />}
      </header>
      {error && <p role="alert" className="rounded-xl border border-you/50 bg-you-bg/30 p-4 text-sm">Could not load the roadmap. {error}</p>}
      {!repo && !error && <p role="status" className="text-sm text-muted-foreground">Loading the roadmap…</p>}
      {repo && !m && <p role={errors.issues ? 'alert' : 'status'} className="text-sm text-muted-foreground">{errors.issues ? `Could not load issues. ${errors.issues}` : 'Loading issues…'}</p>}
      {repo && (
        <>
          <CiPanel runs={store.runs[repo]} info={info[repo]} error={errors.runs} />
          <CustodyPanel repo={repo} lines={custodyLines(store.custody[repo], rows ?? [], now)} error={errors.custody} />
          {wide ? (
            <>
              {nowPanel}{next}{road}{ms}{outcomes}
            </>
          ) : (
            <Tabs tabs={[
              { value: 'now', label: 'Now', content: <div className="grid gap-4">{nowPanel}{next}</div> },
              { value: 'roadmap', label: 'Roadmap', content: road },
              { value: 'milestones', label: 'Milestones', content: ms },
              { value: 'outcomes', label: 'Outcomes', content: outcomes },
            ]} />
          )}
        </>
      )}
    </main>
  )
}
