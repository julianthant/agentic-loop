import { ChevronLeft, ChevronRight, Gauge, Lock } from 'lucide-react'
import { useState } from 'react'
import { Pop, cn } from './components/ui.tsx'
import { ago, byAgent, thresholds, until, usedOf, type AccountsState, type LoopState, type Usage } from './lib/panels.ts'
import { headerButton } from './panels.tsx'

// The list scrolls inside the panel; overscroll stays out of the page.
const list = '-mx-2 grid min-h-0 grid-cols-[minmax(0,1fr)] content-start gap-0.5 overflow-y-auto overscroll-contain border-t pt-2'

const Bar = ({ used, hot }: { used: number; hot?: boolean }) => (
  <span aria-hidden className="h-1.5 w-16 shrink-0 overflow-hidden rounded-full bg-accent">
    <span className={cn('block h-full rounded-full', hot ? 'bg-blk' : 'bg-done')} style={{ width: `${Math.min(100, used)}%` }} />
  </span>
)

function Account({ u, loop, now }: { u: Usage; loop: LoopState | null; now: number }) {
  const over = thresholds(loop?.result).find((o) => o.agent === u.key.agent && o.account === u.key.account)
  const used = usedOf(u)
  const hot = !!over || used >= 100
  const held = !u.available ? (u.reason ?? 'Unavailable') : null
  return (
    <li className="grid grid-cols-[minmax(0,1fr)] gap-1 rounded-lg px-2 py-1.5">
      <div className="flex items-center gap-2">
        <span className="min-w-0 flex-1 truncate font-medium">{u.key.account}<span className="ml-2 text-xs font-normal text-muted-foreground">Orca {ago(u.observed_at, now)}</span></span>
        {held && <span title={held} aria-label={held} className="text-you"><Lock aria-hidden className="size-3.5" /></span>}
        <Bar used={used} hot={hot} /><b className={cn('w-10 text-right tabular-nums', hot && 'text-blk')}>{Math.round(used)}%</b>
      </div>
      {u.windows.map((w) => (
        <div key={w.name} className="flex justify-between gap-2 pl-2 text-xs text-muted-foreground">
          <span className="min-w-0 truncate">{w.name} · resets {until(w.resets_at, now)}</span><span className="tabular-nums">{Math.round(w.used_percent)}%</span>
        </div>
      ))}
      {over && (
        <div className="pl-2 text-xs break-words text-you">
          <Gauge aria-hidden className="mr-1 inline size-3.5" />Over threshold · {over.reason} · one session
          {over.moves.map((m) => <div key={`${m.repository}#${m.issue}/${m.role}`}>{m.repository}#{m.issue} {m.role}: {m.state.startsWith('resting') ? 'resting until a seat frees' : 'moving to another seat'}</div>)}
        </div>
      )}
    </li>
  )
}

function Body({ accounts, loop, now }: { accounts: AccountsState; loop: LoopState | null; now: number }) {
  const [open, setOpen] = useState<string | null>(null)
  const agents = byAgent(accounts.usage, now)
  const picked = agents.find((a) => a.agent === open)
  const updated = <span className="ml-auto text-xs text-muted-foreground">Read {ago(accounts.last_checked_at, now)}</span>
  if (picked) {
    return (
      <>
        <div className="flex items-center gap-2">
          <button type="button" onClick={() => setOpen(null)} aria-label="Back to all agents" className="-ml-1 rounded-md p-1 hover:bg-accent"><ChevronLeft aria-hidden className="size-4" /></button>
          <b className="text-base capitalize">{picked.agent}</b>{updated}
        </div>
        <ul className={list}>{picked.accounts.map((u) => <Account key={u.key.account} u={u} loop={loop} now={now} />)}</ul>
      </>
    )
  }
  return (
    <>
      <div className="flex items-center gap-2"><b className="text-base">Usage</b><span className="text-xs text-muted-foreground">all agents · by used</span>{updated}</div>
      {agents.length === 0 ? <p className="text-muted-foreground">No account usage yet.</p> : (
        <ul className={list}>
          {agents.map((a) => (
            <li key={a.agent}>
              <button type="button" onClick={() => setOpen(a.agent)} className="flex w-full items-center gap-2 rounded-lg px-2 py-2 text-left hover:bg-accent">
                <span className="min-w-0 flex-1 truncate capitalize"><b>{a.agent}</b> <span className="text-muted-foreground">· {a.accounts.length} {a.accounts.length === 1 ? 'account' : 'accounts'}</span></span>
                <span className="text-xs text-muted-foreground">{a.reset ? until(a.reset, now).replace('in ', '') : '—'}</span>
                <Bar used={a.used} hot={a.used >= 100} /><b className="w-10 text-right tabular-nums">{Math.round(a.used)}%</b>
                <ChevronRight aria-hidden className="size-4 text-muted-foreground" />
              </button>
            </li>
          ))}
        </ul>
      )}
    </>
  )
}

// Every agent's usage at a glance, each agent's accounts on drill-in; reads only /api/accounts and the loop's threshold list.
export function UsageButton({ accounts, loop, now }: { accounts: AccountsState | null; loop: LoopState | null; now: number }) {
  return (
    <Pop trigger={<button type="button" disabled={!accounts} className={headerButton}><Gauge aria-hidden className="size-3.5" />Usage</button>}>
      {accounts && (
        // Header stays put, list takes the rest: 70vh, capped to the room Radix leaves minus the panel's padding.
        <div className="grid max-h-[min(70vh,calc(var(--radix-popover-content-available-height)-2rem))] min-w-0 grid-cols-[minmax(0,1fr)] grid-rows-[auto_minmax(0,1fr)] gap-3">
          <Body accounts={accounts} loop={loop} now={now} />
        </div>
      )}
    </Pop>
  )
}
