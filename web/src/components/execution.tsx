import { RotateCw, X } from 'lucide-react'
import { Popover as P, Tooltip as T } from 'radix-ui'
import { createContext, useContext, useEffect, useRef, useState, type ComponentProps, type ReactNode } from 'react'
import { begin, canWrite, cancel, executionRequest, executionStatus, ExecutionError, failure, idle, modeControls, settle,
  type Execution, type ExecutionChange, type Mode, type ModeControl } from '../lib/execution.ts'
import { headerButton } from '../panels.tsx'
import { cn } from './ui.tsx'

type Value = { state: Execution | null; busy: boolean; error: string; loadError: string; token: string; setToken: (token: string) => void;
  reload: () => void; dismiss: () => void; save: (change: ExecutionChange) => void }
const Context = createContext<Value | null>(null)
const reason = (e: unknown, action: 'load' | 'save') => (e instanceof ExecutionError ? e.failure : failure(null, null, action))

export function ExecutionControls({ repo, live, children }: { repo: string; live: unknown; children: ReactNode }) {
  const [state, setState] = useState<Execution | null>(null)
  const [busy, setBusy] = useState(false)
  const [saveError, setSaveError] = useState('')
  const [loadError, setLoadError] = useState('')
  const [token, setToken] = useState('')
  const flight = useRef(idle)
  const lifetime = useRef(new AbortController())
  const load = async () => {
    const started = begin(flight.current, 'load')
    flight.current = started.flight
    if (started.request === null) return
    const signal = lifetime.current.signal
    try {
      const value = await executionRequest(repo, undefined, { signal })
      const done = settle(flight.current, started.request, 'load')
      flight.current = done.flight
      if (done.accept && !signal.aborted) { setState(value); setLoadError('') }
    } catch (e) {
      const done = settle(flight.current, started.request, 'load')
      flight.current = done.flight
      if (done.accept && !signal.aborted) setLoadError(reason(e, 'load').message)
    }
  }
  const save = async (change: ExecutionChange) => {
    if (!state || !canWrite(state, false, token)) return
    const started = begin(flight.current, 'save')
    flight.current = started.flight
    if (started.request === null) return
    const signal = lifetime.current.signal
    setBusy(true)
    setSaveError('')
    let next: { reload: boolean } = { reload: false }
    try {
      const value = await executionRequest(repo, { ...change, revision: state.revision }, { token, signal })
      const done = settle(flight.current, started.request, 'save')
      flight.current = done.flight
      if (!done.accept || signal.aborted) return
      setState(value)
      setToken('')
      next = done
    } catch (e) {
      const done = settle(flight.current, started.request, 'save')
      flight.current = done.flight
      if (!done.accept || signal.aborted) return
      const why = reason(e, 'save')
      setSaveError(why.message)
      if (!why.keepToken) setToken('')
      next = { reload: done.reload || why.reload }
    }
    setBusy(false)
    if (next.reload) void load()
  }
  useEffect(() => {
    lifetime.current = new AbortController()
    void load()
    const timer = setInterval(() => void load(), 15000)
    return () => { lifetime.current.abort(); flight.current = cancel(flight.current); clearInterval(timer) }
  }, [repo])
  const first = useRef(true)
  useEffect(() => {
    if (first.current) { first.current = false; return }
    void load()
  }, [live])
  const value: Value = {
    state, busy, error: saveError || (state ? loadError : ''), loadError, token, setToken: (next) => { setToken(next); setSaveError('') },
    reload: () => void load(), dismiss: () => { setSaveError(''); setLoadError('') }, save: (change) => void save(change),
  }
  return <Context.Provider value={value}>{children}</Context.Provider>
}

const dot: Record<Mode, string> = { running: 'bg-run', paused: 'bg-muted-foreground', stopped: 'bg-faint' }
const segment = 'inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-[13px] font-medium transition-colors pointer-coarse:min-h-11 aria-disabled:cursor-not-allowed'

function Hint({ text, children }: { text: string; children: ReactNode }) {
  return <T.Root>
    <T.Trigger asChild>{children}</T.Trigger>
    <T.Portal><T.Content side="bottom" sideOffset={6} collisionPadding={12}
      className="z-50 max-w-64 rounded-md border bg-popover px-2.5 py-1.5 text-xs text-foreground shadow-[0_8px_24px_-8px_rgb(0_0_0/0.6)]">{text}</T.Content></T.Portal>
  </T.Root>
}

function Segment({ control, onPick, onClick, ...rest }: { control: ModeControl; onPick?: () => void } & ComponentProps<'button'>) {
  return <button type="button" {...rest} aria-pressed={control.current} aria-disabled={control.disabled}
    onClick={(e) => { if (control.disabled) return; onClick?.(e); onPick?.() }}
    className={cn(segment, control.current ? 'bg-accent text-foreground' : 'text-muted-foreground', !control.disabled && 'hover:bg-accent/60 hover:text-foreground',
      control.disabled && !control.current && 'opacity-55')}>
    <span aria-hidden className={cn('size-2 rounded-full', control.current ? dot[control.mode] : 'bg-faint/60')} />{control.label}
  </button>
}

function StopConfirm({ control, onConfirm }: { control: ModeControl; onConfirm: () => void }) {
  const [open, setOpen] = useState(false)
  return <P.Root open={open} onOpenChange={(next) => setOpen(next && !control.disabled)}>
    <Hint text={control.hint}><P.Trigger asChild><Segment control={control} /></P.Trigger></Hint>
    <P.Portal>
      <P.Content aria-label="Confirm stop" side="bottom" align="end" sideOffset={6} collisionPadding={12}
        className="z-50 grid w-[min(300px,calc(100vw-24px))] gap-3 rounded-xl border bg-popover p-3 text-[13px] shadow-[0_12px_32px_-8px_rgb(0_0_0/0.6)]">
        <p>{control.confirm}</p>
        <div className="flex justify-end gap-2">
          <P.Close className={headerButton}>Cancel</P.Close>
          <button type="button" className={cn(headerButton, 'border-blk/50 text-blk hover:bg-blk-bg')} onClick={() => { setOpen(false); onConfirm() }}>Stop project</button>
        </div>
      </P.Content>
    </P.Portal>
  </P.Root>
}

export function ExecutionBar() {
  const execution = useContext(Context)
  if (!execution) return null
  const { state, busy, token, save } = execution
  const controls = modeControls(state, { busy, token })
  const status = executionStatus(state, execution.loadError)
  return <T.Provider delayDuration={300}>
    <div className="ml-auto flex flex-wrap items-center justify-end gap-x-2 gap-y-1">
      <span className="text-xs text-muted-foreground">Project{status && <span role="status"> · {status}</span>}</span>
      {!state && execution.loadError && <button type="button" aria-label="Reload execution state" title={execution.loadError} className={cn(headerButton, 'px-2')} onClick={execution.reload}>
        <RotateCw aria-hidden className="size-3.5" />
      </button>}
      {state?.operator_required && state.writable && <input type="password" autoComplete="off" aria-label="Operator token" placeholder="Operator token" value={token}
        onChange={(e) => execution.setToken(e.target.value)} disabled={busy} className="h-8 w-36 min-w-0 rounded-md border bg-background px-2 text-[13px]" />}
      <div role="group" aria-label="Project execution" aria-busy={busy} className="inline-flex items-center gap-0.5 rounded-lg border bg-card p-0.5">
        {controls.map((control) => control.confirm
          ? <StopConfirm key={control.mode} control={control} onConfirm={() => save({ mode: control.mode })} />
          : <Hint key={control.mode} text={control.hint}><Segment control={control} onPick={() => save({ mode: control.mode })} /></Hint>)}
      </div>
      <ExecutionNotice className="basis-full justify-end" />
    </div>
  </T.Provider>
}

export function ExecutionNotice({ className }: { className?: string }) {
  const execution = useContext(Context)
  if (!execution?.error) return null
  return <div className={cn('flex flex-wrap items-center gap-2 text-[13px]', className)}>
    <p role="alert" className="text-blk">{execution.error}</p>
    <button type="button" className={cn(headerButton, 'px-2 py-1 text-xs')} disabled={execution.busy} onClick={execution.reload}>Reload</button>
    <button type="button" aria-label="Dismiss" className="rounded-md p-1 text-muted-foreground hover:bg-accent hover:text-foreground" onClick={execution.dismiss}><X aria-hidden className="size-3.5" /></button>
  </div>
}

export function ExecutionFeedback() {
  const execution = useContext(Context)
  if (!execution) return null
  return <>
    {execution.state?.operator_required && execution.state.writable && <label className="flex flex-wrap items-center gap-2 text-sm">Operator token
      <input type="password" autoComplete="off" value={execution.token} onChange={(e) => execution.setToken(e.target.value)} disabled={execution.busy}
        className="min-w-0 rounded border bg-background px-2 py-1" />
    </label>}
    <ExecutionNotice />
  </>
}

export function SelectionControl({ scope, number, label, selected }: { scope: 'milestone' | 'feature' | 'ticket'; number: number; label: string; selected?: boolean }) {
  const execution = useContext(Context)
  if (!execution) return null
  const { state, busy, token, save } = execution
  const writable = canWrite(state, busy, token)
  const ticket = scope === 'ticket' ? state?.tickets[number] : undefined
  const enabled = ticket?.selected ?? selected
  return <span className="inline-flex flex-wrap items-center gap-2 text-xs">
    {(enabled === undefined ? [true, false] : [!enabled]).map((value) => <button key={String(value)} type="button" className={headerButton}
      aria-label={`${value ? 'Activate' : 'Hold'} ${label}`} disabled={!writable} onClick={() => save({ scope, number, selected: value })}>{value ? 'Activate' : 'Hold'}</button>)}
    {scope === 'ticket' && <label className="inline-flex items-center gap-1">Priority
      <select aria-label={`Priority for ${label}`} value={ticket?.priority ?? 0} disabled={!writable || !ticket}
        className="rounded border bg-background px-2 py-1" onChange={(e) => save({ scope: 'ticket', number, priority: Number(e.target.value) })}>
        {Array.from({ length: 10 }, (_, n) => <option key={n} value={n}>{n === 0 ? '0 · Normal' : n === 9 ? '9 · Highest' : n}</option>)}
      </select>
    </label>}
    {ticket?.rank != null && <span>Queue #{ticket.rank}</span>}
  </span>
}
