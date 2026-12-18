import { RotateCcw, Settings2, X } from 'lucide-react'
import { Dialog } from 'radix-ui'
import { useRef, useState, type FormEvent } from 'react'
import { baseline, editAccounts, handoffPlan, payload, planGroups, planLimits, projectGroup, setPlanLimit, type Account, type Settings, type Worker } from './lib/worker-settings.ts'
import type { Store } from './lib/model.ts'
import { headerButton } from './panels.tsx'

const input = 'rounded-md border bg-background px-2.5 py-1.5 text-sm text-foreground disabled:opacity-60'
const hint = 'text-xs text-muted-foreground'
const row = 'flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-2.5'
const primary = 'rounded-lg bg-foreground px-4 py-2 text-[13px] font-semibold text-background disabled:opacity-50'
const panel = 'fixed top-1/2 left-1/2 flex max-h-[94dvh] -translate-1/2 flex-col rounded-2xl border bg-card shadow-2xl'
const endpoint = '/api/worker-settings'

function Limit({ label, value, set, disabled, project, mixed }: {
  label: string; value: number | null; set: (n: number) => void; disabled?: boolean; project?: boolean; mixed?: boolean
}) {
  return <input type="number" min="0" max={Number.MAX_SAFE_INTEGER} step="1" required={!project && !mixed} aria-label={label}
    disabled={disabled} placeholder={project ? 'Unlimited' : mixed ? 'Mixed' : undefined} value={value === null || Number.isNaN(value) ? '' : value}
    onChange={(e) => set(e.currentTarget.valueAsNumber)} className={input + (project ? ' w-28' : ' w-20')} />
}

function validCaps(value: Account['sessions'], base: Account['sessions']) {
  const limits = typeof value === 'number' ? [value] : Object.values(value)
  return limits.every((n) => Number.isSafeInteger(n) && n >= 0) ? value : base
}

type Editor = { view: Settings; change: (view: Settings) => void }
type Roster = { issues: Store['issues'] }

function Choices({ view, change, issues, group, count, picked, family, project }: Editor & Roster & {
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
      <legend className="px-1 text-sm font-medium text-you">
        <span aria-live="polite">{picked.length} of {count} {family} {count === 1 ? 'session' : 'sessions'} selected</span>
      </legend>
      {group.map(({ id, repository, issue, role, account, route }) => {
        const checked = view[field].includes(id)
        const title = issues[repository]?.find((item) => item.number === issue)?.title
        return (
          <label key={id} className="flex cursor-pointer items-center gap-3 rounded-md px-2 py-2 hover:bg-accent has-checked:bg-accent/70 has-disabled:cursor-default">
            <input type="checkbox" checked={checked} disabled={!checked && picked.length >= count} className="size-4 shrink-0 accent-you"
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

function ProjectRow({ repo, view, change }: Editor & { repo: string }) {
  const choices = projectGroup(view, repo)
  const update = (n: number) => change({
    ...view, projects: { ...view.projects, [repo]: Number.isNaN(n) ? null : n },
    project_handoffs: view.project_handoffs.filter((id) => !choices.group.some((w) => w.id === id)),
  })
  return (
    <label className={row}>
      <span className="grid gap-0.5 wrap-anywhere">{repo}<span className={hint}>{view.active[repo]} active</span></span>
      <Limit project label={`Concurrent tickets for ${repo}`} value={view.projects[repo]} set={update} />
    </label>
  )
}

function AccountRow({ name, view, change }: Editor & { name: string }) {
  const account = view.accounts[name]
  const { sessions, enabled } = account
  const workers = view.workers.filter((w) => w.account === name)
  const update = (patch: Partial<Account>) => change(editAccounts(view, [name], (entry) => ({ ...entry, ...patch })))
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
    </div>
  )
}

function PlanGroup({ view, change, names, agent, plan }: Editor & { names: string[]; agent: string; plan: string }) {
  const enabled = names.filter(name => view.accounts[name].enabled).length
  const all = enabled === names.length
  const label = `${agent} ${plan}`
  const toggle = (on: boolean) => change(editAccounts(view, names, (entry, name) => ({
    enabled: on, sessions: on ? entry.sessions : validCaps(entry.sessions, view.baseline[name]),
  })))
  return (
    <div className="mt-2 rounded-xl border">
      {plan ? <div className={row + ' rounded-t-xl border-b bg-muted px-3'}>
        <label className="flex min-w-0 cursor-pointer items-center gap-3">
          <input type="checkbox" ref={node => { if (node) node.indeterminate = enabled > 0 && !all }}
            checked={all} aria-label={`Enable all ${label} accounts`} className="size-4 shrink-0 accent-done"
            onChange={e => toggle(e.target.checked)} />
          <span className="grid gap-0.5"><strong className="font-semibold wrap-anywhere">{plan}</strong>
            <span className={hint}>{enabled} of {names.length} enabled</span></span>
        </label>
        <div className="ml-auto flex flex-wrap justify-end gap-2">
          {planLimits(view, names).map(({ family, value }) => (
            <label key={family} className="flex items-center gap-2 text-xs text-muted-foreground">
              {family && family + ' · '}Per account
              <Limit label={`Workers per ${label} account${family ? ' · ' + family : ''}`} value={value} mixed={value === null}
                set={n => change(setPlanLimit(view, names, family, n))} />
            </label>
          ))}
        </div>
      </div> : <p className={hint + ' border-b px-3 py-2'}>Plan unavailable · individual limits</p>}
      <div className="divide-y px-3 sm:pl-8">
        {names.map(name => <AccountRow key={name} name={name} view={view} change={change} />)}
      </div>
    </div>
  )
}

function HandoffDialog({ view, issues, change, cancel, confirm, busy, restoreFocus }: Editor & Roster & {
  cancel: () => void; confirm: () => void; busy: boolean; restoreFocus: () => void
}) {
  const { projects, accounts, projectsReady } = handoffPlan(view)
  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open && !busy) cancel() }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-60 bg-black/70" />
        <Dialog.Content className={panel + ' z-70 w-[min(36rem,94vw)]'}
          onCloseAutoFocus={(event) => { event.preventDefault(); restoreFocus() }}>
          <header className="border-b px-5 py-4">
            <Dialog.Title className="text-[15px] font-semibold">Choose sessions to hand off</Dialog.Title>
            <Dialog.Description className="mt-1 text-[13px] text-muted-foreground">
              Only the sessions you select will receive a handoff request.
            </Dialog.Description>
          </header>
          <fieldset disabled={busy} className="min-h-0 min-w-0 overflow-y-auto overscroll-contain px-5 pt-4">
            {projects.map(({ repo, remaining, ...group }) => (
              <section key={repo}>
                <h3 className="mb-2 flex flex-wrap justify-between gap-1 font-semibold wrap-anywhere">
                  {repo}<span className="font-normal text-muted-foreground">{view.active[repo]} active → {view.projects[repo]} allowed</span>
                </h3>
                {group.count > 0 && <Choices project view={view} issues={issues} change={change} {...group} />}
                {remaining > 0 && <p className={hint + ' mb-3'}>{remaining} more {remaining === 1 ? 'slot must' : 'slots must'} clear. Only tickets with a single active coder can pause now.</p>}
              </section>
            ))}
            {projectsReady && accounts.map(({ name, ...group }) => (
              <section key={JSON.stringify([name, group.family])}>
                <h3 className="mb-2 font-semibold wrap-anywhere">{name}</h3>
                <Choices view={view} issues={issues} change={change} {...group} />
              </section>
            ))}
          </fieldset>
          <footer className="flex justify-end gap-2 border-t px-5 py-4">
            <Dialog.Close disabled={busy} className={headerButton}>Cancel</Dialog.Close>
            <button type="button" className={primary} disabled={busy || !payload(view)} onClick={confirm}>
              {busy ? 'Saving…' : 'Confirm and save'}
            </button>
          </footer>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}

async function request(init?: RequestInit): Promise<Settings> {
  const response = await fetch(endpoint, { cache: 'no-store', signal: AbortSignal.timeout(15000), ...init })
  const body = await response.json()
  if (!response.ok) throw new Error(body.error || `Fleet returned ${response.status}.`)
  return body
}

export function WorkerSettings({ needed, issues }: Roster & { needed: number }) {
  const [open, setOpen] = useState(false)
  const [view, setView] = useState<Settings | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [review, setReview] = useState<Settings | null>(null)
  const operator = useRef<HTMLInputElement>(null)
  const saveButton = useRef<HTMLButtonElement>(null)
  const change = (value: Settings) => { setView(value); setNotice('') }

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
      setReview(null)
      setBusy(false)
    }
  }
  function submit(draft: Settings) {
    const body = payload(draft)
    if (!draft.writable || busy || !body) return
    const headers = new Headers({ 'Content-Type': 'application/json' })
    if (operator.current) {
      headers.set('X-Fleet-Operator-Token', operator.current.value)
      operator.current.value = ''
    }
    setView(draft)
    void load({ method: 'POST', headers, body: JSON.stringify(body), redirect: 'error' })
  }
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!view?.writable || busy) return
    if (handoffPlan(view).review) setReview(view)
    else submit(view)
  }
  return (
    <Dialog.Root open={open} onOpenChange={(next) => {
      if (busy && view) return
      setOpen(next)
      setReview(null)
      setView(null)
      if (next) void load()
    }}>
      <Dialog.Trigger disabled={busy} className={headerButton}>
        <Settings2 aria-hidden className="size-4" />Fleet settings
        {needed > 0 && <span className="text-you">Choose {needed} to hand off</span>}
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/60" />
        <Dialog.Content className={panel + ' z-50 w-[min(42rem,96vw)]'}>
          <header className="flex items-start justify-between gap-3 border-b px-5 py-4">
            <div>
              <Dialog.Title className="text-[15px] font-semibold">Fleet settings</Dialog.Title>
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
                  <p className={hint + ' mt-1'}>Leave blank for unlimited. If a limit requires handoffs, you’ll choose sessions when you save.</p>
                  <div className="mt-2 divide-y">
                    {Object.keys(view.projects).map((repo) => (
                      <ProjectRow key={repo} repo={repo} view={view} change={change} />
                    ))}
                  </div>
                  <div className="mt-4 flex items-center justify-between gap-2 border-t pt-4">
                    <h3 className="font-semibold">Active accounts</h3><span className={hint}>Worker limit</span>
                  </div>
                  <p className={hint + ' mt-1'}>Set a limit for each account on a plan, then adjust individual accounts. Quotas and model restrictions still apply.</p>
                  <div className="mt-4 grid gap-4">
                    {Object.keys(view.agents).map(agent => (
                      <section key={agent} aria-label={agent}>
                        <h4 className="mb-1 font-semibold capitalize">{agent}</h4>
                        {planGroups(view, agent).map(([plan, names]) => (
                          <PlanGroup key={plan} plan={plan} agent={agent} names={names} view={view} change={change} />
                        ))}
                      </section>
                    ))}
                    {!Object.keys(view.accounts).length && <p className={hint}>No accounts configured.</p>}
                  </div>
                </fieldset>
              </div>
              <footer className="grid gap-3 border-t px-5 py-4">
                {error && <p role="alert" className="text-sm text-blk">{error}</p>}
                {notice && <p role="status" className="text-sm text-done">{notice}</p>}
                {!view.writable && <p className="text-sm wrap-anywhere text-muted-foreground">Read only. Open Roadmap on the Fleet host using localhost to change settings.</p>}
                <div className="flex flex-wrap items-center gap-2">
                  <button className={headerButton} type="button" disabled={busy} onClick={() => void load()}>Reload</button>
                  {view.writable && <>
                    <button className={headerButton} type="button" disabled={busy} onClick={() => change(baseline(view))}>
                      <RotateCcw className="size-3.5" aria-hidden />Restore defaults
                    </button>
                    {view.operator_required && <input ref={operator} className={input + ' min-w-0 flex-1 basis-32'} type="password" name="operator" autoComplete="off" required
                      aria-label="Operator token" placeholder="Operator token" title="Private password for saving Fleet settings" disabled={busy} />}
                    <button ref={saveButton} type="submit" disabled={busy} className={primary + ' ml-auto'}>
                      {busy ? 'Working…' : 'Save changes'}
                    </button>
                  </>}
                </div>
              </footer>
            </form>
          )}
          {review && <HandoffDialog view={review} issues={issues} change={setReview} busy={busy}
            cancel={() => setReview(null)} restoreFocus={() => saveButton.current?.focus()} confirm={() => submit(review)} />}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
