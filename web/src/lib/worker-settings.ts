export type Sessions = number | Record<string, number>
export type Account = { enabled: boolean; sessions: Sessions }
export type Worker = { id: string; movable: boolean; can_defer: boolean; account: string; repository: string; issue: number; role: string; family: string | null; route: string }
export type Settings = {
  revision: string
  writable: boolean
  operator_required: boolean
  agents: Record<string, string[]>
  baseline: Record<string, Sessions>
  projects: Record<string, number | null>
  accounts: Record<string, Account>
  workers: Worker[]
  handoffs: string[]
  active: Record<string, number>
  project_handoffs: string[]
}

export function projectGroup(view: Settings, repo: string) {
  const limit = view.projects[repo]
  const group = view.workers.filter((w) => w.repository === repo && w.can_defer)
  const excess = limit === null ? 0 : Math.max(0, view.active[repo] - limit)
  const count = Math.min(group.length, excess)
  const picked = group.filter((w) => view.project_handoffs.includes(w.id))
  return { group, count, picked, remaining: excess - count }
}

export function handoffGroups(view: Settings, name: string) {
  const { enabled, sessions } = view.accounts[name]
  const rows = view.workers.filter((worker) => worker.account === name && !view.project_handoffs.includes(worker.id))
  return [...new Set(rows.map((worker) => worker.family))].flatMap((family) => {
    const running = rows.filter((worker) => worker.family === family)
    const group = running.filter((worker) => worker.movable)
    const limit = typeof sessions === 'number' ? sessions : sessions[family ?? ''] ?? 0
    const count = Math.min(group.length, running.length - (enabled ? limit : 0))
    const picked = group.filter((worker) => view.handoffs.includes(worker.id))
    return count > 0 ? [{ family, group, count, picked }] : []
  })
}

export function handoffPlan(view: Settings) {
  const projects = Object.keys(view.projects).map((repo) => ({ repo, ...projectGroup(view, repo) }))
    .filter(({ count, remaining }) => count || remaining)
  const accounts = Object.keys(view.accounts).flatMap((name) => handoffGroups(view, name).map((group) => ({ name, ...group })))
  const projectsReady = projects.every(({ count, picked }) => count === picked.length)
  return { projects, accounts, projectsReady, review: projects.length > 0 || accounts.length > 0 }
}

export function payload(view: Settings) {
  const { accounts, projects, revision } = view
  const plan = handoffPlan(view)
  if (!plan.projectsReady || plan.accounts.some(({ count, picked }) => count !== picked.length)) return null
  const project_handoffs = plan.projects.flatMap(({ picked }) => picked.map(({ id }) => id))
  const handoffs = plan.accounts.flatMap(({ picked }) => picked.map(({ id }) => id))
  return { revision, accounts, projects, project_handoffs, handoffs }
}

export function baseline(view: Settings): Settings {
  return {
    ...view, handoffs: [], project_handoffs: [],
    projects: Object.fromEntries(Object.keys(view.projects).map((repo) => [repo, null])),
    accounts: Object.fromEntries(Object.entries(view.baseline).map(([name, sessions]) => [name, { enabled: true, sessions }])),
  }
}
