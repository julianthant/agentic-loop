export type Sessions = number | Record<string, number>
export type Account = { enabled: boolean; sessions: Sessions }
export type Worker = { id: string; movable: boolean; can_defer: boolean; account: string; repository: string; issue: number; role: string; family: string | null; route: string }
export type Settings = {
  revision: string
  writable: boolean
  operator_required: boolean
  agents: Record<string, string[]>
  plans: Record<string, string>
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

export function planGroups(view: Settings, agent: string) {
  const groups = new Map<string, string[]>()
  for (const name of view.agents[agent]) {
    const plan = view.plans[name] ?? ''
    const members = groups.get(plan) ?? []
    members.push(name)
    groups.set(plan, members)
  }
  return [...groups].sort(([a], [b]) => a && b ? a.localeCompare(b) : Number(!a) - Number(!b))
}

export function editAccounts(view: Settings, names: string[], edit: (account: Account, name: string) => Account) {
  const accounts = { ...view.accounts }
  for (const name of names) accounts[name] = edit(accounts[name], name)
  const affected = new Set(view.workers.filter((worker) => names.includes(worker.account)).map((worker) => worker.id))
  return { ...view, accounts, handoffs: view.handoffs.filter((id) => !affected.has(id)) }
}

export function planLimits(view: Settings, names: string[]) {
  const values = new Map<string, number[]>()
  for (const name of names) {
    const caps = view.accounts[name].sessions
    for (const [family, n] of Object.entries(typeof caps === 'number' ? { '': caps } : caps)) {
      const limits = values.get(family) ?? []
      limits.push(n)
      values.set(family, limits)
    }
  }
  return [...values].map(([family, ns]) => ({ family, value: ns.every(n => Object.is(n, ns[0])) ? ns[0] : null }))
}

export function setPlanLimit(view: Settings, names: string[], family: string, limit: number) {
  const members = names.filter(name => {
    const caps = view.accounts[name].sessions
    return typeof caps === 'number' ? !family : Object.hasOwn(caps, family)
  })
  return editAccounts(view, members, account => ({
    ...account, sessions: typeof account.sessions === 'number' ? limit : { ...account.sessions, [family]: limit },
  }))
}
