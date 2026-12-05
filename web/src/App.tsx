import { useEffect, useMemo, useState } from 'react'
import { Milestones, NowTable, RoadmapGrid } from './components/board.tsx'
import { Panel, Tabs, cn } from './components/ui.tsx'
import { remaining, strays, type Row } from './lib/model.ts'
import { build, type Model } from './lib/roadmap.ts'
import { useFeed } from './lib/use-data.ts'
import { AccountsPanel, CiPanel, DecisionsPanel, LoopPanel, nextRead } from './panels.tsx'

const link = (row: Row) => (row.html_url ? <a className="hover:underline" href={row.html_url}>#{row.number}</a> : <>#{row.number}</>)

function Counts({ m, open, lost }: { m: Model; open: number; lost: number }) {
  const c = (n: number, label: string, warn = false) => <span className={warn && n ? 'text-you' : undefined}><b className="mr-1.5 text-lg font-bold">{n}</b>{label}</span>
  return (
    <div className="flex flex-wrap items-baseline gap-x-5 gap-y-1.5 text-sm">
      {c(m.now.length, 'in flight')}{c(m.you, 'need you', true)}{c(m.blocked.length, 'blocked')}{c(m.ready.length, 'available')}{c(m.held.length, 'held')}
      <span aria-hidden className="h-5 w-px self-center bg-border" />
      {c(m.overall.done, `of ${m.overall.total} tickets closed`)}{c(open, 'open issues')}{c(lost, 'strays', true)}
    </div>
  )
}

// The cockpit shows every panel at lg (1024px) and up; below it the page splits into tabs.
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
  const { projects, info, store, live, error, errors, check } = useFeed()
  const [picked, setPicked] = useState<string | null>(null)
  const [now, setNow] = useState(Date.now() / 1000)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), 1_000)
    return () => clearInterval(timer)
  }, [])
  const wide = useWide()
  const repo = picked && projects.includes(picked) ? picked : projects[0]
  const rows = (repo && store.issues[repo]) || null
  const milestones = (repo && store.milestones[repo]) || null
  const m = useMemo(() => (repo && rows ? build(rows, milestones ?? [], repo) : null), [repo, rows, milestones])
  const lost = rows ? strays(rows) : []

  const decisions = <DecisionsPanel rows={rows ?? []} mail={store.decisions} error={errors.decisions} now={now} link={link} />
  const loop = <LoopPanel loop={store.loop} error={errors.loop} now={now} onCheck={() => void check('loop')} />
  const accounts = <AccountsPanel accounts={store.accounts} error={errors.accounts} now={now} onCheck={() => void check('accounts')} />
  const nowPanel = m && <Panel id="h-now" title="Now" meta={`${m.now.length} in flight`}><NowTable m={m} /></Panel>
  const road = m && (
    <Panel id="h-road" title="Roadmap" meta="Select a square or a Feature for details">
      <RoadmapGrid m={m} />
    </Panel>
  )
  const ms = m && <section aria-labelledby="h-ms" className="grid gap-3"><h2 id="h-ms" className="text-base font-bold">Milestones</h2><Milestones m={m} /></section>

  return (
    <main className="mx-auto grid max-w-[1440px] grid-cols-[minmax(0,1fr)] gap-4 px-4 pt-6 pb-12 sm:px-6">
      <header className="grid gap-3.5">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
          <h1 className="text-[22px] font-bold tracking-[-0.015em]">Roadmap</h1>
          <nav aria-label="Projects" className="flex flex-wrap gap-1 rounded-[10px] border bg-card p-1">
            {projects.map((name) => (
              <button key={name} type="button" aria-pressed={name === repo} aria-label={name} onClick={() => setPicked(name)}
                className={cn('rounded-md px-3 py-1.5 text-sm font-medium', name === repo ? 'bg-accent text-foreground' : 'text-muted-foreground hover:text-foreground')}>
                {name.split('/').pop()}
              </button>
            ))}
          </nav>
          <div className="ml-auto flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
            <span>{nextRead(repo ? store.status?.next_poll_at?.[repo] : null, now)}</span>
            <span role="status" className={cn('inline-flex items-center gap-1.5', !live && 'text-you')}>
              <span aria-hidden className={cn('size-2 rounded-full', live ? 'bg-done' : 'border border-you')} />{live ? 'Live' : 'Reconnecting…'}
            </span>
          </div>
        </div>
        {m && <Counts m={m} open={remaining(rows ?? [])} lost={lost.length} />}
      </header>
      {error && <p role="alert" className="rounded-[10px] border border-you/50 bg-card p-4 text-sm">Could not load the roadmap. {error}</p>}
      {!repo && !error && <p role="status" className="text-sm text-muted-foreground">Loading the roadmap…</p>}
      {repo && !m && <p role={errors.issues ? 'alert' : 'status'} className="text-sm text-muted-foreground">{errors.issues ? `Could not load issues. ${errors.issues}` : 'Loading issues…'}</p>}
      {repo && (
        <>
          <CiPanel runs={store.runs[repo]} info={info[repo]} error={errors.runs} />
          {lost.length > 0 && (
            <section aria-labelledby="h-strays" className="rounded-[10px] border border-you/50 bg-card p-4">
              <h2 id="h-strays" className="mb-1 text-sm font-semibold">Strays · {lost.length} open issues the loop cannot see (no card or no milestone)</h2>
              <ul className="grid gap-0.5">{lost.map((row) => <li key={row.number} className="text-sm">{link(row)} {row.title} <span className="text-xs text-muted-foreground">· {row.card ? 'no milestone' : 'no card'}</span></li>)}</ul>
            </section>
          )}
          {wide ? (
            <>
              <div className="grid grid-cols-3 items-start gap-4">{decisions}{loop}{accounts}</div>
              {nowPanel}{road}{ms}
            </>
          ) : (
            <Tabs tabs={[
              { value: 'now', label: 'Now', content: <>{decisions}{nowPanel}</> },
              { value: 'roadmap', label: 'Roadmap', content: road },
              { value: 'milestones', label: 'Milestones', content: ms },
              { value: 'fleet', label: 'Fleet', content: <>{loop}{accounts}</> },
            ]} />
          )}
        </>
      )}
    </main>
  )
}
