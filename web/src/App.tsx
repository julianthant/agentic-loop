import { TriangleAlert } from 'lucide-react'
import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { CustodyPanel } from './components/custody.tsx'
import { HealthPanel } from './components/health.tsx'
import { Milestones, NowTable, RoadmapGrid } from './components/board.tsx'
import { Heading, Mark, Panel, Tabs, cn } from './components/ui.tsx'
import { remaining, strays, type Row } from './lib/model.ts'
import { healthOf } from './lib/health.ts'
import { build, type Model } from './lib/roadmap.ts'
import { useFeed } from './lib/use-data.ts'
import { custodyLines, decisions, span, waitingItems } from './lib/panels.ts'
import { CiPanel, LoopButton, LoopPanel, nextRead } from './panels.tsx'
import { UsageButton } from './usage.tsx'

const link = (row: Row) => (row.html_url ? <a className="hover:underline" href={row.html_url}>#{row.number}</a> : <>#{row.number}</>)

function Counts({ m, open, lost }: { m: Model; open: number; lost: number }) {
  const stat = (mark: ReactNode, n: number, label: string, warn = false) => (
    <li className={cn('flex items-center gap-2 px-4 py-2.5', warn && n > 0 && 'text-you')}>
      {mark}<b className="text-lg font-bold tabular-nums">{n}</b><span className="text-[13px] text-muted-foreground">{label}</span>
    </li>
  )
  return (
    <ul aria-label="Counts" className="grid grid-cols-2 rounded-xl border bg-card sm:flex sm:flex-wrap sm:divide-x">
      {stat(<Mark kind="run" />, m.now.length, 'in flight')}
      {stat(<Mark kind="you" />, m.you, 'need you', true)}
      {stat(<Mark kind="blk" />, m.blocked.length, 'blocked')}
      {stat(<Mark kind="ready" />, m.ready.length, 'available')}
      {stat(<Mark kind="held" />, m.held.length, 'held')}
      {stat(null, m.project.total, 'tickets')}
      {stat(<Mark kind="done" />, m.project.remaining, 'remaining')}
      {stat(null, open, 'open issues')}
      {stat(null, lost, 'strays', true)}
    </ul>
  )
}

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
  const resources = repo ? store.custody[repo] : undefined
  const pending = decisions(rows ?? [], store.loop?.result?.decisions?.filter((flag) => flag.repository === repo),
    resources, repo, store.issues)
  const waiting = waitingItems(rows ?? [], resources, repo, store.issues)

  const nowPanel = m && <Panel id="h-now" title="Now" meta={`${m.now.length} in flight`}><NowTable m={m} /></Panel>
  const road = m && (
    <Panel id="h-road" title="Roadmap" meta="Select a square or a Feature for details">
      <RoadmapGrid m={m} />
    </Panel>
  )
  const ms = m && <section aria-labelledby="h-ms" className="grid gap-3"><Heading id="h-ms">Milestones</Heading><Milestones m={m} /></section>

  return (
    <main className="mx-auto grid max-w-[1440px] grid-cols-[minmax(0,1fr)] gap-4 px-4 pt-6 pb-12 sm:px-6">
      <header className="grid gap-3.5">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
          <h1 className="text-[22px] font-bold tracking-[-0.015em]">Roadmap</h1>
          <nav aria-label="Projects" className="flex flex-wrap gap-1 rounded-xl border bg-card p-1">
            {projects.map((name) => (
              <button key={name} type="button" aria-pressed={name === repo} aria-label={name} onClick={() => setPicked(name)}
                className={cn('rounded-lg px-3.5 py-1.5 text-sm font-medium transition-colors', name === repo ? 'bg-accent text-foreground shadow-[0_1px_2px_rgb(0_0_0/0.4)]' : 'text-muted-foreground hover:bg-accent/50 hover:text-foreground')}>
                {name.split('/').pop()}
              </button>
            ))}
          </nav>
          <div className="ml-auto flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
            <span>{nextRead(repo ? store.status?.next_poll_at?.[repo] : null, now)}</span>
            <span role="status" className={cn('inline-flex items-center gap-1.5', !live && 'text-you')}>
              <span aria-hidden className={cn('size-2 rounded-full', live ? 'bg-done' : 'border border-you')} />{live ? 'Live' : 'Reconnecting…'}
            </span>
            <LoopButton loop={store.loop} error={errors.loop} now={now} onCheck={() => void check('loop')} />
            <UsageButton accounts={store.accounts} loop={store.loop} now={now} />
          </div>
        </div>
        {m && <Counts m={m} open={remaining(rows ?? [])} lost={lost.length} />}
      </header>
      {error && <p role="alert" className="rounded-xl border border-you/50 bg-you-bg/30 p-4 text-sm">Could not load the roadmap. {error}</p>}
      {!repo && !error && <p role="status" className="text-sm text-muted-foreground">Loading the roadmap…</p>}
      {repo && !m && <p role={errors.issues ? 'alert' : 'status'} className="text-sm text-muted-foreground">{errors.issues ? `Could not load issues. ${errors.issues}` : 'Loading issues…'}</p>}
      <div className="grid gap-4 md:grid-cols-2">
        <Panel id="h-test-slots" title="WSL test slots" meta={store.testSlots ? `${store.testSlots.holders.length} / ${store.testSlots.capacity} in use` : undefined}>
          {errors['test-slots'] ? <p role="alert" className="text-sm text-you">Could not load WSL test slots.</p>
            : !store.testSlots ? <p role="status" className="text-sm text-muted-foreground">Loading test slots…</p>
            : store.testSlots.holders.length > 0 ? (
              <ul className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
                {store.testSlots.holders.map((slot) => (
                  <li key={`${slot.repository}#${slot.issue}`}>
                    <a className="hover:underline" href={`https://github.com/${slot.repository}/issues/${slot.issue}`}>{slot.repository}#{slot.issue}</a>
                    <span className="ml-2 tabular-nums text-muted-foreground">{span(now - slot.taken_at)}</span>
                  </li>
                ))}
              </ul>
            ) : <p className="text-sm text-muted-foreground">{store.testSlots.capacity ? 'No slots in use.' : 'WSL testing is disabled.'}</p>}
        </Panel>
        <LoopPanel loop={store.loop} events={repo ? store.events[repo] : undefined} repo={repo} error={errors.loop} eventError={errors.events} now={now} />
      </div>
      {repo && (
        <>
          <CiPanel runs={store.runs[repo]} info={info[repo]} error={errors.runs} />
          <HealthPanel repo={repo} health={healthOf(store.runner[repo], now)} error={errors.runner} />
          <CustodyPanel repo={repo} lines={custodyLines(store.custody[repo], rows ?? [], now)} error={errors.custody} />
          {([{ id: 'h-decisions', title: 'Needs a decision', items: pending }, { id: 'h-waiting', title: 'Waiting', items: waiting }])
            .map(({ id, title, items }) => items.length > 0 && (
            <Panel key={id} id={id} title={title}>
              <ul className="grid gap-1 text-sm">
                {items.map(({ row, step, key }) => (
                  <li key={key} className="min-w-0 break-words">{link(row)} {row.title}<p className={cn('line-clamp-2', id === 'h-decisions' ? 'text-you' : 'text-muted-foreground')} title={step}>{step}</p></li>
                ))}
              </ul>
            </Panel>
          ))}
          {lost.length > 0 && (
            <section aria-labelledby="h-strays" className="rounded-xl border border-you/50 bg-you-bg/30 p-4">
              <h2 id="h-strays" className="mb-1.5 inline-flex items-center gap-2 text-sm font-semibold"><TriangleAlert aria-hidden className="size-4 text-you" />Strays · {lost.length} open issues the loop cannot see (no card or no milestone)</h2>
              <ul className="grid gap-0.5">{lost.map((row) => <li key={row.number} className="text-sm">{link(row)} {row.title} <span className="text-xs text-muted-foreground">· {row.card ? 'no milestone' : 'no card'}</span></li>)}</ul>
            </section>
          )}
          {wide ? (
            <>
              {nowPanel}{road}{ms}
            </>
          ) : (
            <Tabs tabs={[
              { value: 'now', label: 'Now', content: nowPanel },
              { value: 'roadmap', label: 'Roadmap', content: road },
              { value: 'milestones', label: 'Milestones', content: ms },
            ]} />
          )}
        </>
      )}
    </main>
  )
}
