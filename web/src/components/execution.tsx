import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { executionRequest, type Execution, type ExecutionChange } from '../lib/execution.ts'
import { headerButton } from '../panels.tsx'

const Context = createContext<{ state: Execution | null; busy: boolean; error: string; token: string; setToken: (token: string) => void; refresh: () => void; save: (change: ExecutionChange) => void } | null>(null)
export function ExecutionControls({ repo, children }: { repo: string; children: ReactNode }) {
  const [state, setState] = useState<Execution | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [token, setToken] = useState('')
  const pending = useRef(false)
  const generation = useRef(0)
  const lifetime = useRef(new AbortController())
  const refresh = async () => {
    if (pending.current) return
    const request = ++generation.current
    try {
      const value = await executionRequest(repo, undefined, { signal: lifetime.current.signal })
      if (request === generation.current && !lifetime.current.signal.aborted) { setState(value); setError('') }
    } catch (e) { if (request === generation.current && !lifetime.current.signal.aborted) setError(String(e)) }
  }
  useEffect(() => {
    lifetime.current = new AbortController()
    pending.current = false
    setBusy(false)
    setState(null)
    setToken('')
    void refresh()
    const timer = setInterval(() => void refresh(), 15000)
    return () => { lifetime.current.abort(); generation.current++; clearInterval(timer) }
  }, [repo])
  const save = async (change: ExecutionChange) => {
    if (!state || pending.current) return
    const request = ++generation.current
    pending.current = true
    setBusy(true)
    setError('')
    try {
      const value = await executionRequest(repo, { ...change, revision: state.revision }, { token, signal: lifetime.current.signal })
      if (request === generation.current) setState(value)
    } catch (e) { if (request === generation.current) setError(e instanceof Error ? e.message : String(e)) }
    finally { if (request === generation.current) { pending.current = false; setBusy(false); setToken('') } }
  }
  return <Context.Provider value={{ state, busy, error, token, setToken, refresh: () => void refresh(), save: change => void save(change) }}>
    <section aria-label="Fleet execution" className="grid gap-3 rounded-xl border bg-card p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="mr-auto font-semibold">Project execution · {state?.mode ?? 'Loading'}</h2>
        {(['running', 'paused', 'stopped'] as const).map((mode, index) => <button key={mode} className={headerButton} type="button"
          disabled={busy || !state?.writable || state.mode === mode || (state.roadmap_only && mode === 'running')} onClick={() => void save({ mode })}>{['Start', 'Pause', 'Stop'][index]}</button>)}
        <button type="button" className={headerButton} disabled={busy} onClick={() => void refresh()}>Refresh</button>
      </div>
      <p className="text-xs text-muted-foreground">{state?.roadmap_only
        ? 'Roadmap only. You can adjust settings and plan tickets. The scheduler is off.'
        : 'Start admits selected work when the global loop is running. Pause lets current work finish. Stop asks coders to save handoffs at safe points. Reviews may finish.'}</p>
      {state && !state.writable && <p role="status" className="text-sm">Execution controls are read-only on this connection.</p>}
      <ExecutionFeedback />
    </section>
    {children}
  </Context.Provider>
}

export function ExecutionFeedback() {
  const execution = useContext(Context)
  if (!execution) return null
  return <>
    {execution.state?.operator_required && <label className="flex flex-wrap items-center gap-2 text-sm">Operator token
      <input type="password" autoComplete="off" value={execution.token} onChange={e => execution.setToken(e.target.value)} disabled={execution.busy}
        className="min-w-0 rounded border bg-background px-2 py-1" />
    </label>}
    {execution.error && <div className="flex flex-wrap items-center gap-2"><p role="alert" className="text-sm text-you">{execution.error}</p><button type="button" className={headerButton} disabled={execution.busy} onClick={execution.refresh}>Refresh execution</button></div>}
  </>
}

export function SelectionControl({ scope, number, label, selected }: { scope: 'milestone' | 'feature' | 'ticket'; number: number; label: string; selected?: boolean }) {
  const execution = useContext(Context)
  if (!execution) return null
  const { state, busy, save } = execution
  const ticket = scope === 'ticket' ? state?.tickets[number] : undefined
  const enabled = ticket?.selected ?? selected
  return <span className="inline-flex flex-wrap items-center gap-2 text-xs">
    {(enabled === undefined ? [true, false] : [!enabled]).map(value => <button key={String(value)} type="button" className={headerButton}
      aria-label={`${value ? 'Activate' : 'Hold'} ${label}`} disabled={busy || !state?.writable} onClick={() => save({ scope, number, selected: value })}>{value ? 'Activate' : 'Hold'}</button>)}
    {scope === 'ticket' && <label className="inline-flex items-center gap-1">Priority
      <select aria-label={`Priority for ${label}`} value={ticket?.priority ?? 0} disabled={busy || !state?.writable || !ticket}
        className="rounded border bg-background px-2 py-1" onChange={e => save({ scope: 'ticket', number, priority: Number(e.target.value) })}>
        {Array.from({ length: 10 }, (_, n) => <option key={n} value={n}>{n === 0 ? '0 · Normal' : n === 9 ? '9 · Highest' : n}</option>)}
      </select>
    </label>}
    {ticket?.rank != null && <span>Queue #{ticket.rank}</span>}
  </span>
}
