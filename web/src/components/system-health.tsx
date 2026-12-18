import { Activity, CircleAlert, CircleCheck, OctagonAlert } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'
import { healthView, parseHealth, type SystemHealth } from '../lib/system-health.ts'
import { headerButton } from '../panels.tsx'
import { cn, Pop } from './ui.tsx'

const tone = { healthy: 'text-done', degraded: 'text-muted-foreground', critical: 'text-blk' }

export function SystemHealthButton({ children }: { children: ReactNode }) {
  const [health, setHealth] = useState<SystemHealth | null>()
  useEffect(() => {
    let closed = false
    let timer: number
    const load = async () => {
      try {
        const response = await fetch('/api/health', { cache: 'no-store', signal: AbortSignal.timeout(10_000) })
        if (!response.ok) throw new Error('Health unavailable')
        const next = parseHealth(await response.json())
        if (!closed) setHealth(next)
      } catch {
        if (!closed) setHealth(null)
      }
      if (!closed) timer = window.setTimeout(load, 30_000)
    }
    void load()
    return () => { closed = true; window.clearTimeout(timer) }
  }, [])
  const label = health?.status ?? (health === null ? 'unavailable' : 'checking')
  return <>
    <Pop label="Fleet health" trigger={
      <button type="button" className={cn(headerButton, health ? tone[health.status] : 'text-muted-foreground')}>
        <Activity aria-hidden className="size-4" />Health · <span className="capitalize">{label}</span>
      </button>
    }>
      <h2 className="font-semibold">Fleet health{health && <span className={tone[health.status]}> · {healthView(health).summary}</span>}</h2>
      {!health ? <p role="status">{health === null ? 'Report unavailable. Check the service with roadmap health.' : 'Checking…'}</p> : <HealthBody health={health} />}
    </Pop>
    {health?.roadmap_only ? <span>Roadmap only</span> : health && children}
  </>
}

const icon = { healthy: CircleCheck, degraded: CircleAlert, critical: OctagonAlert }

function HealthBody({ health }: { health: SystemHealth }) {
  const { groups } = healthView(health)
  return <>
    <ul aria-label="Health groups" className="grid gap-2">
      {groups.map((group) => {
        const Icon = icon[group.status]
        return <li key={group.name} className="grid grid-cols-[16px_minmax(0,1fr)] gap-x-2 break-words">
          <Icon aria-hidden className={cn('mt-0.5 size-4', tone[group.status])} />
          <p className="flex flex-wrap items-baseline justify-between gap-x-3">
            <strong className="font-medium">{group.name}</strong>
            <span className={cn('text-xs', group.status === 'healthy' ? 'text-muted-foreground' : tone[group.status])}>
              {group.status === 'healthy' ? `${group.count} ${group.count === 1 ? 'check' : 'checks'} healthy` : `${group.failing.length} of ${group.count} ${group.status}`}
            </span>
          </p>
          {group.failing.map((row) => <div key={`${row.name} ${row.detail}`} className="col-start-2 mt-1 grid gap-0.5 text-[13px]">
            <p><span className="font-medium">{row.name}</span> <span className="text-muted-foreground">· {row.detail}</span></p>
            {row.recovery && <p>{row.recovery}</p>}
          </div>)}
        </li>
      })}
    </ul>
    {health.projects.length > 0 && <ul aria-label="Projects" className="grid gap-1 border-t pt-3 text-[13px]">
      {health.projects.map((p) => <li key={p.repository} className="flex flex-wrap justify-between gap-x-3 break-words">
        <span className="min-w-0">{p.repository}</span>
        <span className="text-muted-foreground"><span className="capitalize">{p.mode}</span> · {p.selected} selected</span>
      </li>)}
    </ul>}
  </>
}
