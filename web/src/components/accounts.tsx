// Accounts in a dialog: who can take work now, and when each held account comes back.
import { RefreshCw, X } from 'lucide-react'
import { Dialog as D } from 'radix-ui'
import type { CSSProperties } from 'react'
import { ago, resetOf, until, type AccountsState, type Usage } from '../lib/panels.ts'
import { Mark, cn } from './ui.tsx'

const button = 'inline-flex items-center gap-1.5 rounded-lg border bg-card px-3 py-1.5 text-[13px] font-medium transition-colors hover:bg-accent disabled:text-muted-foreground'

// One usage window as a meter: the share used, and when it resets. A full window takes the accent.
function Meter({ name, used, resets, now }: { name: string; used: number; resets: number | null; now: number }) {
  const full = used >= 100
  return (
    <div className="grid gap-1" aria-label={`${name} ${Math.round(used)}% used${resets ? `, resets ${until(resets, now)}` : ''}`}>
      <div className="flex items-baseline justify-between gap-2 text-xs">
        <span className="text-muted-foreground">{name}</span>
        <b className={cn('font-semibold tabular-nums', full && 'text-you')}>{Math.round(used)}%</b>
      </div>
      <div aria-hidden className="h-1.5 overflow-hidden rounded-full bg-muted">
        <div className={cn('h-full rounded-full', full ? 'bg-you' : used >= 80 ? 'bg-foreground/80' : 'bg-muted-foreground/70')} style={{ width: `${Math.min(100, used)}%` }} />
      </div>
      <span className="text-xs text-muted-foreground">{resets ? `resets ${until(resets, now)}` : '\u00a0'}</span>
    </div>
  )
}

function Account({ u, names, now }: { u: Usage; names: string[]; now: number }) {
  const back = resetOf(u, now)
  return (
    <li className="grid grid-cols-[minmax(0,1fr)_repeat(var(--n),7.5rem)] items-start gap-x-5 gap-y-2 py-3 max-sm:grid-cols-2" style={{ '--n': names.length } as CSSProperties}>
      <div className="flex min-w-0 items-start gap-2.5 max-sm:col-span-2">
        <Mark kind={u.available ? 'ready' : 'you'} className="mt-0.5" />
        <div className="min-w-0">
          <p className="flex items-center gap-2">
            <span className="truncate text-[13px] font-semibold">{u.key.account}</span>
            <span className="rounded bg-accent px-1.5 text-xs text-muted-foreground">{u.key.host}</span>
          </p>
          <p className={cn('text-xs', u.available ? 'text-muted-foreground' : 'text-you')}>
            {u.available ? 'Available' : `${u.reason ?? 'Unavailable'}${back != null ? ` · back ${until(back, now)}` : ''}`}
          </p>
        </div>
      </div>
      {names.map((name) => {
        const w = u.windows.find((x) => x.name === name)
        return w ? <Meter key={name} name={name} used={w.used_percent} resets={w.resets_at} now={now} /> : <span key={name} className="pt-0.5 text-xs text-muted-foreground">{name} —</span>
      })}
    </li>
  )
}

export function AccountsDialog({ accounts, error, now, onCheck }: { accounts: AccountsState | null; error?: string; now: number; onCheck: () => void }) {
  const usage = accounts?.usage ?? []
  const at = accounts?.last_checked_at ?? accounts?.result?.checked_at
  const free = usage.filter((u) => u.available).length
  // Accounts group by agent; inside a group, held accounts lead, then the rest by name.
  const groups = [...new Set(usage.map((u) => u.key.agent))].sort().map((agent) => {
    const list = usage.filter((u) => u.key.agent === agent)
      .sort((a, b) => +a.available - +b.available || a.key.account.localeCompare(b.key.account) || a.key.host.localeCompare(b.key.host))
    return { agent, list, free: list.filter((u) => u.available).length, names: [...new Set(list.flatMap((u) => u.windows.map((w) => w.name)))] }
  })
  return (
    <D.Root>
      <D.Trigger className={button}>Accounts{accounts && <span className="text-muted-foreground tabular-nums">{free}/{usage.length}</span>}</D.Trigger>
      <D.Portal>
        <D.Overlay className="fixed inset-0 z-40 bg-black/60" />
        <D.Content aria-label="Accounts" className="pop fixed top-1/2 left-1/2 z-50 grid max-h-[84vh] w-[min(720px,calc(100vw-24px))] -translate-x-1/2 -translate-y-1/2 grid-rows-[auto_minmax(0,1fr)] rounded-xl border bg-popover shadow-[0_24px_48px_-12px_rgb(0_0_0/0.7)]">
          <header className="grid gap-3 border-b p-5">
            <div className="flex items-start gap-3">
              <div className="grid gap-0.5">
                <D.Title className="text-base font-bold">Accounts</D.Title>
                <D.Description className="text-xs text-muted-foreground">Checked {ago(at, now)}</D.Description>
              </div>
              <span className="ml-auto flex items-center gap-2">
                <button type="button" disabled={!!accounts?.pending} onClick={onCheck} className={button}>
                  <RefreshCw aria-hidden className={cn('size-3.5', accounts?.pending && 'animate-spin')} />{accounts?.pending ? 'Checking…' : 'Check now'}
                </button>
                <D.Close aria-label="Close" className="grid size-8 place-items-center rounded-md text-muted-foreground hover:bg-accent hover:text-foreground"><X aria-hidden className="size-4" /></D.Close>
              </span>
            </div>
            {usage.length > 0 && (
              <div className="grid gap-2">
                <p className="text-sm"><b className="text-2xl font-bold tabular-nums">{free}</b><span className="text-muted-foreground"> of {usage.length} available</span>
                  {free < usage.length && <span className="text-you"> · {usage.length - free} held</span>}</p>
                <div aria-hidden className="flex h-1.5 gap-0.5 overflow-hidden rounded-full bg-muted">
                  <span className="bg-foreground/80" style={{ flexGrow: free }} /><span className="bg-you" style={{ flexGrow: usage.length - free }} />
                </div>
              </div>
            )}
          </header>
          <div className="min-h-0 overflow-y-auto px-5 pb-4">
            {error && <p role="alert" className="mt-3 rounded-md border border-you/50 bg-you-bg/40 p-2 text-sm">Could not update. {error}</p>}
            {!accounts ? <p role="status" className="py-4 text-sm text-muted-foreground">Loading…</p>
              : !usage.length ? <p className="py-4 text-sm text-muted-foreground">No accounts reported yet.</p>
              : groups.map((g) => (
                <section key={g.agent} aria-label={g.agent} className="pt-4">
                  <h3 className="sticky top-0 z-10 flex items-baseline gap-2 bg-popover py-1.5 text-[13px] font-bold capitalize">
                    {g.agent}<span className="text-xs font-normal text-muted-foreground normal-case">{g.free} of {g.list.length} available</span>
                  </h3>
                  <ul className="divide-y">{g.list.map((u) => <Account key={`${u.key.account}@${u.key.host}`} u={u} names={g.names} now={now} />)}</ul>
                </section>
              ))}
          </div>
        </D.Content>
      </D.Portal>
    </D.Root>
  )
}
