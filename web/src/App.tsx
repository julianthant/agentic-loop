import { useEffect, useState } from 'react'
import { milestoneViews, remaining, strays, type Row, type Ticket } from './lib/model.ts'
import { span } from './lib/panels.ts'
import { useFeed } from './lib/use-data.ts'
import { AccountsPanel, CiPanel, DecisionsPanel, LoopPanel, nextRead } from './panels.tsx'

const age = span
const link = (row: Row) => (row.html_url ? <a className="underline-offset-2 hover:underline" href={row.html_url}>#{row.number}</a> : <>#{row.number}</>)

function TicketRow({ t }: { t: Ticket }) {
  const closed = t.row.state === 'closed'
  return (
    <li className={`grid grid-cols-[3.5rem_1fr_auto] items-baseline gap-3 py-1.5 text-sm ${closed ? 'text-zinc-500' : ''}`}>
      <span className="text-zinc-400">{link(t.row)}</span>
      <span className="min-w-0">
        <span className="block truncate">{t.row.title}</span>
        {t.step && <span className="block truncate text-xs text-zinc-400">{t.step}</span>}
      </span>
      <span className="text-right text-xs text-zinc-400">
        {closed ? 'Closed' : t.stage}
        {t.lease && <span className="block">{t.lease.role} · {age(t.lease.age)}{t.lease.restarts > 0 && ` · ${t.lease.restarts} restarts`}</span>}
      </span>
    </li>
  )
}

export default function App() {
  const { projects, info, store, live, error, errors, check } = useFeed()
  const [picked, setPicked] = useState<string | null>(null)
  const [now, setNow] = useState(Date.now() / 1000)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), 1_000)
    return () => clearInterval(timer)
  }, [])
  const repo = picked && projects.includes(picked) ? picked : projects[0]
  const rows = (repo && store.issues[repo]) || []
  const milestones = (repo && store.milestones[repo]) || []
  const lost = repo ? strays(rows) : []
  const views = milestoneViews(rows, milestones, now)

  return (
    <main className="mx-auto grid max-w-5xl gap-5 px-4 py-8">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <h1 className="text-xl font-bold">Roadmap</h1>
        <nav aria-label="Projects" className="flex flex-wrap gap-1">
          {projects.map((name) => (
            <button key={name} aria-pressed={name === repo} onClick={() => setPicked(name)}
              className={`rounded-md border px-3 py-1 text-sm ${name === repo ? 'border-zinc-300 bg-zinc-800' : 'border-zinc-700 text-zinc-400'}`}>
              {name}
            </button>
          ))}
        </nav>
        <span className="ml-auto text-xs text-zinc-400">{nextRead(repo ? store.status?.next_poll_at?.[repo] : null, now)}</span>
        <span role="status" className={`text-xs text-xs ${live ? 'text-zinc-400' : 'text-amber-400'}`}>{live ? 'Live' : 'Reconnecting…'}</span>
      </header>
      {error && <p role="alert" className="rounded-md border border-amber-500/50 p-3 text-sm">Could not load the roadmap. {error}</p>}
      {!repo && !error && <p role="status" className="text-sm text-zinc-400">Loading the roadmap…</p>}
      {repo && (
        <>
          <CiPanel runs={store.runs[repo]} info={info[repo]} error={errors.runs} />
          <div className="grid gap-5 md:grid-cols-2">
            <LoopPanel loop={store.loop} error={errors.loop} now={now} onCheck={() => void check('loop')} />
            <AccountsPanel accounts={store.accounts} error={errors.accounts} now={now} onCheck={() => void check('accounts')} />
          </div>
          <DecisionsPanel rows={rows} mail={store.decisions} error={errors.decisions} now={now} link={link} />
          <p className="text-sm text-zinc-300">Remaining <b>{remaining(rows)}</b> open · Strays <b className={lost.length ? 'text-amber-400' : ''}>{lost.length}</b> <span className="text-zinc-500">(should be 0)</span></p>
          {lost.length > 0 && (
            <section aria-label="Strays" className="rounded-md border border-amber-500/50 p-3">
              <h2 className="mb-1 text-sm font-semibold">Open issues with no card or no milestone · {lost.length}</h2>
              <ul>{lost.map((row) => <li key={row.number} className="text-sm">{link(row)} {row.title} <span className="text-xs text-zinc-400">{row.card ? 'no milestone' : 'no card'}</span></li>)}</ul>
            </section>
          )}
          {views.map((v) => (
            <section key={v.milestone.number} aria-label={v.milestone.title} className="rounded-lg border border-zinc-700 bg-zinc-900 p-4">
              <h2 className="flex items-baseline gap-3 text-base font-bold">
                {v.milestone.title}
                <span className="ml-auto text-sm font-normal text-zinc-400"><b className="text-zinc-100">{v.closed}</b>/{v.total} closed · {v.remaining} remaining</span>
              </h2>
              {v.features.length > 0 && (
                <ul className="mt-2 border-t border-zinc-800 pt-2">
                  {v.features.map((f) => (
                    <li key={f.row.number} className="flex gap-3 py-1 text-sm">
                      <span className="text-zinc-400">{link(f.row)}</span>
                      <span className="min-w-0 truncate">{f.row.title}</span>
                      <span className="ml-auto whitespace-nowrap text-xs text-zinc-400">{f.done}/{f.total} here{f.elsewhere > 0 && ` · ${f.elsewhere} elsewhere`}</span>
                    </li>
                  ))}
                </ul>
              )}
              <ul className="mt-2 divide-y divide-zinc-800 border-t border-zinc-800">
                {v.tickets.map((t) => <TicketRow key={t.row.number} t={t} />)}
              </ul>
            </section>
          ))}
        </>
      )}
    </main>
  )
}
