import { Activity } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'
import { parseHealth, type SystemHealth } from '../lib/system-health.ts'
import { headerButton } from '../panels.tsx'
import { cn, Pop } from './ui.tsx'

const tone = { healthy: 'text-done', degraded: 'text-you', critical: 'text-blk' }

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
      <h2 className="font-semibold">Fleet health</h2>
      {!health ? <p role="status">{health === null ? 'Report unavailable. Check the service with roadmap health.' : 'Checking…'}</p> :
        <>
          {health.checks.map((row, index) => (
            <div key={index} className="grid gap-1 border-t pt-2 break-words">
              <div className="flex flex-wrap items-center justify-between gap-1">
                <strong className="font-medium">{row.name}</strong>
                <span className={cn('text-xs capitalize', tone[row.status])}>{row.status}</span>
              </div>
              <p className="text-[13px] text-muted-foreground">{row.detail}</p>
              {row.recovery && <p className="text-[13px]">{row.recovery}</p>}
            </div>
          ))}
          {health.projects.map((p) => <p key={p.repository} className="break-words border-t pt-2 text-[13px]">
            {p.repository} · {p.mode} · {p.selected} selected
          </p>)}
        </>}
    </Pop>
    {health?.roadmap_only ? <span>Roadmap only</span> : health && children}
  </>
}
