import { OctagonX, RefreshCw } from 'lucide-react'
import type { ReactNode } from 'react'
import { Heading, Mark, cn } from './components/ui.tsx'
import type { Row } from './lib/model.ts'
import { accountName, ago, decisions, loopHealth, mailDecisions, redRuns, resetOf, until, type AccountsState, type LoopState, type Mail, type ProjectInfo, type Run } from './lib/panels.ts'

const card = 'min-w-0 rounded-xl border bg-card p-5'
const muted = 'text-xs text-muted-foreground'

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

function CheckNow({ pending, onClick }: { pending: boolean; onClick: () => void }) {
  return (
    <button type="button" disabled={pending} onClick={onClick} className="inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[13px] font-medium transition-colors hover:bg-accent active:bg-accent/60 disabled:text-muted-foreground">
      <RefreshCw aria-hidden className={cn('size-3.5', pending && 'animate-spin')} />{pending ? 'Checking…' : 'Check now'}
    </button>
  )
}

export function LoopPanel({ loop, error, now, onCheck }: { loop: LoopState | null; error?: string; now: number; onCheck: () => void }) {
  const health = loopHealth(loop, now)
  const result = loop?.result
  const status = !health.up ? 'Down' : result?.paused ? 'Paused' : 'Running'
  return (
    <Panel title="Loop" error={error} loading={!loop} aside={<CheckNow pending={!!loop?.pending} onClick={onCheck} />}
      empty={loop && !result ? 'The loop has not checked yet. Start it with `fleet loop`.' : undefined}>
      {result && (
        <>
          <p className="text-sm">
            <span className={cn('mr-1 inline-flex h-6 items-center gap-1.5 rounded-md px-2 text-xs font-semibold', !health.up ? 'bg-you-bg text-you' : result.paused ? 'bg-you-bg text-you' : 'bg-done-bg text-done')}>
              <Mark kind={!health.up ? 'blk' : result.paused ? 'held' : 'done'} className="size-3.5" />{status}
            </span>
            <span className="text-muted-foreground"> · {health.why} · next check {until(result.next_check_at, now)}</span>
          </p>
          {result.hosts_down.length > 0 && <p className="mt-1 text-sm text-you">Hosts down: {result.hosts_down.join(', ')}</p>}
          <h3 className="mt-3 text-sm font-semibold">Last actions</h3>
          {result.actions.length === 0 ? <p className={muted}>None in the last check.</p> : (
            <ul className="divide-y divide-border text-sm">
              {result.actions.map((a, i) => (
                <li key={i} className="flex gap-3 py-1"><span className="text-muted-foreground">#{a.issue}</span><span>{a.kind} {a.role}</span><span className="ml-auto text-xs text-muted-foreground">{a.state}</span></li>
              ))}
            </ul>
          )}
        </>
      )}
    </Panel>
  )
}

export function AccountsPanel({ accounts, error, now, onCheck }: { accounts: AccountsState | null; error?: string; now: number; onCheck: () => void }) {
  const at = accounts?.last_checked_at ?? accounts?.result?.checked_at
  return (
    <Panel title="Accounts" error={error} loading={!accounts} empty={accounts && accounts.usage.length === 0 ? 'No accounts reported yet.' : undefined}
      aside={<><span className={muted}>Checked {ago(at, now)}</span><CheckNow pending={!!accounts?.pending} onClick={onCheck} /></>}>
      <p className="text-sm"><b>{accounts?.usage.filter((u) => u.available).length}</b> of {accounts?.usage.length} available</p>
      <ul className="mt-1 max-h-72 divide-y divide-border overflow-y-auto pr-1 text-sm">
        {accounts?.usage.map((u) => {
          const reset = resetOf(u, now)
          return (
            <li key={accountName(u)} className="py-1.5">
              <div className="flex gap-3">
                <span className="min-w-0 truncate">{accountName(u)}</span>
                <b className={`ml-auto whitespace-nowrap ${u.available ? 'text-done' : 'text-you'}`}>{u.available ? 'Available' : u.reason ?? 'Unavailable'}</b>
              </div>
              <p className={muted}>
                {u.windows.map((w) => `${w.name} ${Math.round(w.used_percent)}%${w.resets_at ? ` (resets ${until(w.resets_at, now)})` : ''}`).join(' · ') || 'No usage windows'}
                {reset != null && ` · back ${until(reset, now)}`}
              </p>
            </li>
          )
        })}
      </ul>
    </Panel>
  )
}

export function DecisionsPanel({ rows, mail, error, now, link }: {
  rows: Row[]; mail: Mail[] | null; error?: string; now: number; link: (row: Row) => ReactNode
}) {
  const list = decisions(rows)
  const asked = mailDecisions(mail)
  const count = list.length + asked.length
  return (
    <Panel title={`Needs a decision · ${count}`} error={error} loading={false} empty={count === 0 ? 'Nothing waits on a decision.' : undefined}>
      <ul className="divide-y divide-border text-sm">
        {asked.map((m) => (
          <li key={m.message_id} className="py-1">
            <span className="text-muted-foreground">{m.kind === 'question' ? 'Question' : 'Failed report'}</span> {m.subject}
            <span className={`block ${muted}`}>{m.sender} · {ago(m.received_at, now)}{m.forward_id ? ' · sent to the orchestrator' : ' · waiting for the orchestrator tab'}</span>
          </li>
        ))}
        {list.map(({ row, step }) => (
          <li key={row.number} className="flex gap-2 py-1.5"><Mark kind="you" className="mt-0.5" />
            <span className="min-w-0"><span className="text-muted-foreground">{link(row)}</span> {row.title}{step && <span className={`block ${muted}`}>{step}</span>}</span></li>
        ))}
      </ul>
    </Panel>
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
