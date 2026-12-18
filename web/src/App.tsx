import { useEffect, useMemo, useState } from 'react'
import { CustodyChip, CustodyPanel } from './components/custody.tsx'
import { SystemHealthButton } from './components/system-health.tsx'
import { HealthChip } from './components/health.tsx'
import { OutcomesPanel } from './components/outcomes.tsx'
import { StatusStrip, NeedsYou } from './components/active.tsx'
import { ActiveTable, Milestones, RoadmapGrid } from './components/board.tsx'
import { StaleSince } from './components/details.tsx'
import { TicketPlan } from './components/ticket-plan.tsx'
import { Toast } from './components/toast.tsx'
import { Region, card, cn } from './components/ui.tsx'
import { activeView } from './lib/active.ts'
import { openingProject } from './lib/model.ts'
import { chipOf, healthOf } from './lib/health.ts'
import { build } from './lib/roadmap.ts'
import { useFeed } from './lib/use-data.ts'
import { clock, custodyLines, custodyView, staleSources, withSignals } from './lib/panels.ts'
import { updateNotice } from './lib/updates.ts'
import { CiPanel, LoopButton, UpdateStatus } from './panels.tsx'
import { WorkerSettings } from './worker-settings.tsx'
import { ExecutionBar, ExecutionControls } from './components/execution.tsx'
import { UsageButton } from './usage.tsx'

const PICK = 'roadmap.project'
const JUMPS = [
  { href: '#h-active', label: 'Active' },
  { href: '#h-road', label: 'Waves' },
  { href: '#h-ms', label: 'Milestones' },
  { href: '#h-outcomes', label: 'Outcomes' },
]
export default function App() {
  const { projects, info, store, leases, live, error, errors, samples, check, toast, dismissToast } = useFeed()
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
  const notice = repo ? updateNotice(samples[repo], store.status, errors, repo, now) : null
  const staleIssues = repo ? staleSources(samples[repo], store.status, repo).find(({ name }) => name === 'issues')?.meta : undefined
  const staleSince = staleIssues ? (staleIssues.last_good_at != null ? clock(staleIssues.last_good_at, now) : 'an unknown time') : null
  const milestones = (repo && store.milestones[repo]) || null
  const custody = repo ? store.custody[repo] : undefined
  const leased = repo ? leases[repo] : undefined
  const m = useMemo(() => (repo && rows ? build(rows, milestones ?? [], repo, custody, store.issues, { leases: leased, loop: store.loop }) : null),
    [repo, rows, milestones, custody, store.issues, leased, store.loop])

  const view = useMemo(() => (m && repo ? activeView([...m.by.values()], repo) : null), [m, repo])
  const lines = repo ? custodyLines(store.custody[repo], rows ?? [], now) : []
  const custodyIdle = custodyView(lines).idle
  const custodyShown = !custodyIdle || !!errors.custody
  const needsShown = !!m && !!view?.needsYou.length
  return (
    <StaleSince value={staleSince}>
    <main className="mx-auto grid max-w-[1440px] grid-cols-[minmax(0,1fr)] gap-4 px-4 pt-6 pb-12 sm:px-6">
      <header className="grid gap-2">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
          <h1 className="text-xl font-semibold tracking-[-0.01em]">Roadmap</h1>
          <nav aria-label="Projects" className="flex flex-wrap gap-1">
            {projects.map((name) => (
              <button key={name} type="button" aria-pressed={name === repo} aria-label={name} onClick={() => pick(name)}
                className={cn('rounded-md px-2.5 py-1.5 text-sm font-medium transition-colors pointer-coarse:min-h-11', name === repo ? 'bg-accent text-foreground' : 'text-muted-foreground hover:bg-accent/50 hover:text-foreground')}>
                {name.split('/').pop()}
              </button>
            ))}
          </nav>
          <div className="ml-auto flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
            <UpdateStatus live={live} notice={notice} next={repo ? store.status?.next_poll_at?.[repo] : null} now={now} />
            {repo && <HealthChip repo={repo} chip={chipOf(healthOf(store.runner[repo], now), errors.runner)} />}
            <SystemHealthButton><LoopButton loop={store.loop} error={errors.loop} now={now} onCheck={() => void check('loop')} /></SystemHealthButton>
            <UsageButton accounts={store.accounts} loop={store.loop} now={now} />
            <WorkerSettings issues={store.issues} needed={loopResult?.handoffs_needed ?? 0} />
          </div>
        </div>
        {m && view && <StatusStrip key={repo} m={m} view={view} />}
      </header>
      {error && <p role="alert" className="rounded-xl border border-blk/50 bg-blk-bg/30 p-4 text-sm">Could not load the roadmap. {error}</p>}
      {!repo && !error && <p role="status" className="text-sm text-muted-foreground">Loading the roadmap…</p>}
      {repo && !m && <p role={errors.issues ? 'alert' : 'status'} className="text-sm text-muted-foreground">{errors.issues ? `Could not load issues. ${errors.issues}` : 'Loading issues…'}</p>}
      {repo && (
        <>
          <CiPanel runs={store.runs[repo]} info={info[repo]} error={errors.runs} />
          <ExecutionControls key={repo} repo={repo} live={store.issues[repo]}>
          <nav aria-label="Sections" className="sticky top-0 z-20 -mx-4 flex flex-wrap items-start gap-x-1 gap-y-1 border-b bg-background px-4 py-1.5 sm:-mx-6 sm:px-6">
            {JUMPS.map((jump) => (
              <a key={jump.href} href={jump.href} className="rounded-md px-2.5 py-1.5 text-[13px] font-medium text-muted-foreground transition-colors hover:bg-accent/50 hover:text-foreground">{jump.label}</a>
            ))}
            <ExecutionBar />
          </nav>
          <div className="mt-2 grid grid-cols-[minmax(0,1fr)] gap-10">
            <Region id="h-active" title="Active" meta="A live coder or reviewer, or CI, review or landing in flight, by milestone in queue order"
              right={custodyShown ? undefined : <CustodyChip lines={lines} />}>
              {(custodyShown || needsShown) && (
                <div className={cn('grid grid-cols-[minmax(0,1fr)] items-start gap-4', custodyShown && needsShown && 'md:grid-cols-2')}>
                  {custodyShown && <CustodyPanel m={m} repo={repo} lines={lines} error={errors.custody} />}
                  {needsShown && <NeedsYou m={m!} view={view!} />}
                </div>
              )}
              {m && view && <ActiveTable m={m} sections={view.groups} />}
            </Region>
            {m && view && (
              <>
                <Region id="h-road" title="Waves" right={<TicketPlan m={m} repo={repo} />} meta="Select a ticket for what it is about or a Feature for its dependencies">
                  <div className={card}><RoadmapGrid m={m} /></div>
                </Region>
                <Region id="h-ms" title="Milestones" meta="Closed of total tickets and open work by state"><Milestones m={m} /></Region>
              </>
            )}
            <OutcomesPanel outcomes={store.outcomes[repo]} error={errors.outcomes} now={now} />
          </div>
          </ExecutionControls>
        </>
      )}
      <Toast toast={toast} onDismiss={dismissToast} />
    </main>
    </StaleSince>
  )
}
