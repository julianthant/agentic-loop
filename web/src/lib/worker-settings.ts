export type Sessions = number | Record<string, number>
export type Account = { enabled: boolean; sessions: Sessions }
export type Worker = { id: string; movable: boolean; account: string; repository: string; issue: number; role: string; family: string | null; route: string }
export type Settings = {
  revision: string
  writable: boolean
  baseline: Record<string, Sessions>
  projects: Record<string, number | null>
  accounts: Record<string, Account>
  workers: Worker[]
  handoffs: string[]
}

export function handoffGroups(view: Settings, name: string) {
  const { enabled, sessions } = view.accounts[name]
  const rows = view.workers.filter((worker) => worker.account === name)
  return [...new Set(rows.map((worker) => worker.family))].flatMap((family) => {
    const running = rows.filter((worker) => worker.family === family)
    const group = running.filter((worker) => worker.movable)
    const limit = typeof sessions === 'number' ? sessions : sessions[family ?? ''] ?? 0
    const count = Math.min(group.length, running.length - (enabled ? limit : 0))
    const picked = group.filter((worker) => view.handoffs.includes(worker.id))
    return count > 0 ? [{ family, group, count, picked }] : []
  })
}

export function payload(view: Settings) {
  const { accounts, projects, revision } = view
  const groups = Object.keys(accounts).flatMap((name) => handoffGroups(view, name))
  if (groups.some(({ count, picked }) => count !== picked.length)) return null
  return { revision, accounts, projects, handoffs: groups.flatMap(({ picked }) => picked.map(({ id }) => id)) }
}

export function baseline(view: Settings): Settings {
  return {
    ...view, handoffs: [],
    projects: Object.fromEntries(Object.keys(view.projects).map((repo) => [repo, null])),
    accounts: Object.fromEntries(Object.entries(view.baseline).map(([name, sessions]) => [name, { enabled: true, sessions }])),
  }
}
