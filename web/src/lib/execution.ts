export type Mode = 'running' | 'paused' | 'stopped'
export type Execution = {
  revision: string
  mode: Mode
  writable: boolean
  roadmap_only: boolean
  operator_required: boolean
  tickets: Record<string, { selected: boolean; priority: number; rank: number | null }>
}
export type Selection = { scope: 'milestone' | 'feature' | 'ticket'; number: number; selected: boolean }
export type ExecutionChange = Selection | { mode: Mode } | { scope: 'ticket'; number: number; priority: number }
export type ModeControl = { mode: Mode; label: string; current: boolean; disabled: boolean; hint: string; confirm: string | null }
export type Failure = { message: string; reload: boolean; keepToken: boolean }

const MODES: { mode: Mode; label: string; meaning: string }[] = [
  { mode: 'running', label: 'Running', meaning: 'Admit selected work while the global loop runs.' },
  { mode: 'paused', label: 'Paused', meaning: 'Admit no new work. Current work finishes.' },
  { mode: 'stopped', label: 'Stopped', meaning: 'Coders save handoffs at safe points and stop. Reviews may finish.' },
]

export function canWrite(state: Execution | null, busy: boolean, token: string) {
  return !!state && state.writable && !busy && (!state.operator_required || token.trim() !== '')
}

function blocked(state: Execution | null, mode: Mode, busy: boolean, token: string) {
  if (!state) return 'Loading execution state.'
  if (!state.writable) return 'Execution is read-only on this connection.'
  if (state.roadmap_only && mode === 'running') return 'The scheduler is off in Roadmap-only mode.'
  if (busy) return 'Saving the last change…'
  if (state.operator_required && !token.trim()) return 'Enter the operator token to change the mode.'
  return null
}

export function modeControls(state: Execution | null, { busy, token }: { busy: boolean; token: string }): ModeControl[] {
  return MODES.map(({ mode, label, meaning }) => {
    const current = state?.mode === mode
    const reason = current ? null : blocked(state, mode, busy, token)
    return {
      mode, label, current, disabled: current || reason !== null,
      hint: current ? `Current mode. ${meaning}` : reason ?? meaning,
      confirm: mode === 'stopped' ? 'Stop this project? Coders save handoffs at safe points and stop. Reviews may finish.' : null,
    }
  })
}

export function executionStatus(state: Execution | null, loadError: string) {
  if (!state) return loadError ? 'Unavailable' : 'Loading'
  if (state.roadmap_only) return 'Roadmap only'
  if (!state.writable) return 'Read-only'
  return null
}

export function failure(status: number | null, body: unknown, action: 'load' | 'save'): Failure {
  const said = typeof (body as { error?: unknown } | null)?.error === 'string' ? (body as { error: string }).error : ''
  const reload = status === 409
  const keepToken = status !== 401 && status !== 403
  if (status === null) return { message: 'Could not reach the tracking service.', reload, keepToken }
  if (said) return { message: said, reload, keepToken }
  if (reload) return { message: 'The plan or settings changed. The latest state is loaded; review it and try again.', reload, keepToken }
  return { message: action === 'load' ? `Could not load execution state (${status}).` : `Could not change execution (${status}).`, reload, keepToken }
}

export function parseExecution(value: unknown): Execution {
  const v = value as Execution | null
  if (!v || typeof v.revision !== 'string' || !MODES.some((m) => m.mode === v.mode) || typeof v.writable !== 'boolean' ||
    typeof v.roadmap_only !== 'boolean' || typeof v.operator_required !== 'boolean' || !v.tickets || typeof v.tickets !== 'object') {
    throw new Error('Invalid execution state')
  }
  return v
}

export type Flight = { generation: number; saving: boolean; queued: boolean }
export const idle: Flight = { generation: 0, saving: false, queued: false }

export function begin(flight: Flight, kind: 'load' | 'save'): { flight: Flight; request: number | null } {
  if (flight.saving) return { flight: kind === 'load' ? { ...flight, queued: true } : flight, request: null }
  const generation = flight.generation + 1
  return { flight: { generation, saving: kind === 'save', queued: false }, request: generation }
}

export function settle(flight: Flight, request: number, kind: 'load' | 'save') {
  if (request !== flight.generation) return { flight, accept: false, reload: false }
  if (kind === 'load') return { flight, accept: true, reload: false }
  return { flight: { ...flight, saving: false, queued: false }, accept: true, reload: flight.queued }
}

export const cancel = (flight: Flight): Flight => ({ generation: flight.generation + 1, saving: false, queued: false })

export class ExecutionError extends Error {
  readonly failure: Failure
  constructor(failure: Failure) {
    super(failure.message)
    this.failure = failure
  }
}

export async function executionRequest(repo: string, change?: ExecutionChange & { revision: string }, options: { token?: string; signal?: AbortSignal } = {}): Promise<Execution> {
  const action = change ? 'save' : 'load'
  const timeout = AbortSignal.timeout(15000)
  let response: Response
  try {
    response = await fetch(`/api/execution?${new URLSearchParams({ repo })}`, {
      cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: options.signal ? AbortSignal.any([options.signal, timeout]) : timeout,
      ...(change ? { method: 'POST', headers: { 'Content-Type': 'application/json', ...(options.token ? { 'X-Fleet-Operator-Token': options.token } : {}) }, body: JSON.stringify(change) } : {}),
    })
  } catch (error) {
    if (options.signal?.aborted) throw error
    throw new ExecutionError(failure(null, null, action))
  }
  const body = await response.json().catch(() => null)
  if (!response.ok) throw new ExecutionError(failure(response.status, body, action))
  try {
    return parseExecution(body)
  } catch {
    throw new ExecutionError(failure(response.status, null, action))
  }
}
