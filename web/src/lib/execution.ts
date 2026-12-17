export type Execution = {
  revision: string
  mode: 'running' | 'paused' | 'stopped'
  writable: boolean
  roadmap_only: boolean
  operator_required: boolean
  tickets: Record<string, { selected: boolean; priority: number; rank: number | null }>
}
export type Selection = { scope: 'milestone' | 'feature' | 'ticket'; number: number; selected: boolean }
export type ExecutionChange = Selection | { mode: Execution['mode'] } | { scope: 'ticket'; number: number; priority: number }
export async function executionRequest(repo: string, change?: ExecutionChange & { revision: string }, options: { token?: string; signal?: AbortSignal } = {}): Promise<Execution> {
  const response = await fetch(`/api/execution?${new URLSearchParams({ repo })}`, {
    cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: options.signal ? AbortSignal.any([options.signal, AbortSignal.timeout(15000)]) : AbortSignal.timeout(15000),
    ...(change ? { method: 'POST', headers: { 'Content-Type': 'application/json', ...(options.token ? { 'X-Fleet-Operator-Token': options.token } : {}) }, body: JSON.stringify(change) } : {}),
  })
  if (!response.ok) throw Error(response.status === 409 ? 'Settings changed. Refresh before saving again.' : `Could not update execution (${response.status}).`)
  return response.json()
}
