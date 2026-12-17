import { RotateCcw, Settings2, X } from 'lucide-react'
import { Dialog } from 'radix-ui'
import { useState, type FormEvent } from 'react'
import { baseline, handoffGroups, payload, projectGroup, type Account, type Settings, type Worker } from './lib/worker-settings.ts'
import type { Store } from './lib/model.ts'
import { headerButton } from './panels.tsx'

const input = 'rounded-md border bg-background px-2.5 py-1.5 text-sm text-foreground disabled:opacity-60'
const hint = 'text-xs text-muted-foreground'
const row = 'flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-2.5'
const endpoint = '/api/worker-settings'

function Limit({ label, value, set, disabled, project }: {
  label: string; value: number | null; set: (n: number) => void; disabled?: boolean; project?: boolean
}) {
  return <input type="number" min="0" max={Number.MAX_SAFE_INTEGER} step="1" required={!project} aria-label={label}
    disabled={disabled} placeholder={project ? 'Unlimited' : undefined} value={value === null || Number.isNaN(value) ? '' : value}
    onChange={(e) => set(e.currentTarget.valueAsNumber)} className={input + (project ? ' w-28' : ' w-20')} />
}

function validCaps(value: Account['sessions'], base: Account['sessions']) {
  const limits = typeof value === 'number' ? [value] : Object.values(value)
  return limits.every((n) => Number.isSafeInteger(n) && n >= 0) ? value : base
}

type Editor = { view: Settings; change: (view: Settings) => void; issues: Store['issues'] }

function Choices({ view, change, issues, group, count, picked, family, project }: Editor & {
  group: Worker[]; count: number; picked: Worker[]; family?: string | null; project?: boolean
}) {
  const field = project ? 'project_handoffs' : 'handoffs'
  const select = (id: string, checked: boolean) => {
    const changed = checked ? [...view[field], id] : view[field].filter((key) => key !== id)
    const handoffs = project ? view.handoffs.filter((key) => key !== id) : changed
    change({ ...view, handoffs, [field]: changed })
  }
  return (
    <fieldset className="mb-3 grid min-w-0 gap-1 rounded-lg border border-you/40 bg-you-bg/25 p-3">
      <legend className="px-1 text-sm font-medium text-you">Choose {count} {family} {count === 1 ? 'session' : 'sessions'} to hand off · {picked.length} selected</legend>
      {group.map(({ id, repository, issue, role, account, route }) => {
        const checked = view[field].includes(id)
        const title = issues[repository]?.find((item) => item.number === issue)?.title
        return (
          <label key={id} className="flex cursor-pointer items-center gap-3 rounded-md px-2 py-2 hover:bg-accent has-checked:bg-accent/70">
            <input type="checkbox" checked={checked} className="size-4 shrink-0 accent-you"
              onChange={(e) => select(id, e.target.checked)} />
            <span className="grid gap-0.5 wrap-anywhere">
              <span className="font-medium">{!project && repository} #{issue} {title}</span>
              <span className={hint}>{account} · {role} · {route}</span>
            </span>
          </label>
        )
      })}
      <p className="mt-1 text-[13px] text-muted-foreground">{project
        ? 'Selected sessions save a handoff and pause. Fleet resumes those tickets when a slot opens.'
        : 'Selected workers save a handoff and move to another eligible account when one has room.'}</p>
    </fieldset>
  )
}

function ProjectRow({ repo, view, issues, change }: Editor & { repo: string }) {
  const choices = projectGroup(view, repo)
  const update = (n: number) => change({
    ...view, projects: { ...view.projects, [repo]: Number.isNaN(n) ? null : n },
    project_handoffs: view.project_handoffs.filter((id) => !choices.group.some((w) => w.id === id)),
  })
  return (
    <div>
      <label className={row}>
        <span className="grid gap-0.5 wrap-anywhere">{repo}<span className={hint}>{view.active[repo]} active</span></span>
        <Limit project label={`Concurrent tickets for ${repo}`} value={view.projects[repo]} set={update} />
      </label>
      {choices.count > 0 && <Choices project view={view} issues={issues} change={change} {...choices} />}
      {choices.remaining > 0 && <p className={hint + ' mb-3'}>{choices.remaining} more slots must clear. Only tickets with a single active coder can pause now.</p>}
    </div>
  )
}

function AccountRow({ name, view, issues, change }: Editor & { name: string }) {
  const account = view.accounts[name]
  const { sessions, enabled } = account
  const workers = view.workers.filter((w) => w.account === name)
  const update = (patch: Partial<Account>) => change({
    ...view, accounts: { ...view.accounts, [name]: { ...account, ...patch } },
    handoffs: view.handoffs.filter((id) => !workers.some((w) => w.id === id)),
  })
  const count = workers.length
  const fixed = workers.filter((w) => !w.movable)
  const base = view.baseline[name]
  return (
    <div>
      <div className={row}>
        <label className="flex min-w-0 cursor-pointer items-center gap-3">
          <input type="checkbox" checked={enabled} onChange={(e) => update({ enabled: e.target.checked, sessions: e.target.checked ? sessions : validCaps(sessions, base) })}
            aria-label={`Enable ${name}`} className="size-4 shrink-0 accent-done" />
          <span className="grid min-w-0 gap-0.5">
            <span className="font-medium wrap-anywhere">{name}</span>
            <span className={hint}>{enabled ? `${count} running` : `Off · ${count} running`} · Default {typeof base === 'number' ? base : Object.entries(base).map(([k, v]) => `${k} ${v}`).join(', ')}</span>
          </span>
        </label>
        <div className="ml-auto flex flex-wrap justify-end gap-2">
          {typeof sessions === 'number'
            ? <Limit label={`Workers on ${name}`} value={sessions} disabled={!enabled} set={(n) => update({ sessions: n })} />
            : Object.entries(sessions).map(([family, value]) => (
              <label className="flex items-center gap-2 text-xs text-muted-foreground" key={family}>
                {family}<Limit label={`${family} workers on ${name}`} value={value} disabled={!enabled}
                  set={(n) => update({ sessions: { ...sessions, [family]: n } })} />
              </label>
            ))}
        </div>
      </div>
      {fixed.length > 0 && <p className={hint + ' mb-2'}>Finishing in place · {fixed.map((w) => `${w.repository} #${w.issue} ${w.role}`).join(', ')}</p>}
      {handoffGroups(view, name).map((choices) => (
        <Choices key={choices.family ?? name} view={view} issues={issues} change={change} {...choices} />
      ))}
    </div>
  )
}

async function request(init?: RequestInit): Promise<Settings> {
  const response = await fetch(endpoint, { cache: 'no-store', signal: AbortSignal.timeout(15000), ...init })
  const body = await response.json()
  if (!response.ok) throw new Error(body.error || `Fleet returned ${response.status}.`)
  return body
}

export function WorkerSettings({ needed, issues }: { needed: number; issues: Store['issues'] }) {
  const [open, setOpen] = useState(false)
  const [view, setView] = useState<Settings | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const change = (value: Settings) => { setView(value); setNotice('') }
  const body = view && payload(view)
  async function load(init?: RequestInit) {
    setBusy(true)
    setNotice('')
    setError('')
    try {
      setView(await request(init))
      if (init) setNotice('Saved. Fleet applies these settings on its next tick.')
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not reach Fleet.')
    } finally {
      setBusy(false)
    }
  }
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!view?.writable || busy || !body) return
    const token = event.currentTarget.elements.namedItem('operator') as HTMLInputElement
    const headers = { 'Content-Type': 'application/json', 'X-Fleet-Operator-Token': token.value }
    token.value = ''
    void load({ method: 'POST', headers, body: JSON.stringify(body), redirect: 'error' })
  }
  return (
    <Dialog.Root open={open} onOpenChange={(next) => {
      if (busy && view) return
      setOpen(next)
      setView(null)
      if (next) void load()
    }}>
      <Dialog.Trigger disabled={busy} className={headerButton}>
        <Settings2 aria-hidden className="size-4" />Fleet settings
        {needed > 0 && <span className="text-you">Choose {needed} to hand off</span>}
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/60" />
        <Dialog.Content className="fixed top-1/2 left-1/2 z-50 flex max-h-[94dvh] w-[min(42rem,96vw)] -translate-1/2 flex-col rounded-2xl border bg-card shadow-2xl">
          <header className="flex items-start justify-between gap-3 border-b px-5 py-4">
            <div>
              <Dialog.Title className="text-lg font-semibold">Fleet settings</Dialog.Title>
              <Dialog.Description className="mt-1 text-[13px] text-muted-foreground">Fleet reads changes on its next tick. Saving keeps a parked Fleet paused.</Dialog.Description>
            </div>
            <Dialog.Close disabled={busy && !!view} aria-label="Close settings" className="rounded-md p-2 hover:bg-accent"><X className="size-4" /></Dialog.Close>
          </header>
          {!view ? <div className="p-5" role="status">{error || 'Loading settings…'}
            {error && <button className={headerButton + ' ml-2'} onClick={() => void load()}>Retry</button>}</div> : (
            <form onSubmit={save} className="flex min-h-0 flex-col">
              <div className="min-h-0 overflow-y-auto overscroll-contain px-5 py-4">
                <fieldset disabled={busy || !view.writable} className="min-w-0">
                  <h3 className="font-semibold">Concurrent tickets per project</h3>
                  <p className={hint + ' mt-1'}>Lower a limit to choose which sessions hand off. Zero pauses new starts. Leave blank for unlimited.</p>
                  <div className="mt-2 divide-y">
                    {Object.keys(view.projects).map((repo) => (
                      <ProjectRow key={repo} repo={repo} view={view} issues={issues} change={change} />
                    ))}
                  </div>
                  <div className="mt-4 flex items-center justify-between gap-2 border-t pt-4">
                    <h3 className="font-semibold">Active accounts</h3><span className={hint}>Worker limit</span>
                  </div>
                  <p className={hint + ' mt-1'}>Check the accounts Fleet can use. Quota and model restrictions still apply.</p>
                  <div className="mt-2 divide-y">
                    {Object.keys(view.accounts).map((name) => <AccountRow key={name} name={name} view={view} issues={issues} change={change} />)}
                    {!Object.keys(view.accounts).length && <p className={hint}>No accounts configured.</p>}
                  </div>
                </fieldset>
              </div>
              <footer className="grid gap-3 border-t px-5 py-4">
                {error && <p role="alert" className="text-sm text-blk">{error}</p>}
                {notice && <p role="status" className="text-sm text-done">{notice}</p>}
                {!view.writable && <p className="text-sm wrap-anywhere text-you">Read only. Set FLEET_OPERATOR_TOKEN_SHA256 on the Fleet server to enable changes.</p>}
                {view.writable && !body && <p role="status" className="text-sm text-you">Choose the required workers for each handoff before saving.</p>}
                <div className="flex flex-wrap items-center gap-2">
                  <button className={headerButton} type="button" disabled={busy} onClick={() => void load()}>Reload</button>
                  {view.writable && <>
                    <button className={headerButton} type="button" disabled={busy} onClick={() => change(baseline(view))}>
                      <RotateCcw className="size-3.5" aria-hidden />Restore defaults
                    </button>
                    <input className={input + ' min-w-0 flex-1 basis-32'} type="password" name="operator" autoComplete="off" required
                      aria-label="Operator token" placeholder="Operator token" title="Private password for saving Fleet settings" disabled={busy} />
                    <button type="submit" disabled={busy || !body} className="rounded-lg bg-foreground px-4 py-2 text-[13px] font-semibold text-background disabled:opacity-50">
                      {busy ? 'Working…' : 'Save changes'}
                    </button>
                  </>}
                </div>
              </footer>
            </form>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
