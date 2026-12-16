import type { ReactNode } from 'react'
import type { Model } from '../lib/roadmap.ts'
import { TicketName } from './details.tsx'
import { Panel, cn } from './ui.tsx'
import type { custodyLines } from '../lib/panels.ts'

type Line = ReturnType<typeof custodyLines>[number]
type Who = Line['queue'][number]

function Holder({ m, repo, entry, children }: { m: Model | null; repo: string; entry: Who; children?: ReactNode }) {
  if (entry.issue === null) return <>Operator · {entry.reason}{children}</>
  const row = m?.by.get(entry.issue)
  return (
    <>
      <a className="hover:underline" href={`https://github.com/${repo}/issues/${entry.issue}`}>#{entry.issue}</a>{children}
      <span className="block">{m && row ? <TicketName m={m} row={row} /> : entry.title}</span>
    </>
  )
}

export function CustodyPanel({ m, repo, lines, error }: { m: Model | null; repo: string; lines: Line[]; error?: string }) {
  if (!error && lines.length === 0) return null
  return (
    <Panel id="h-custody" title="Custody" meta={lines.length ? `${lines.filter((l) => l.holder).length} / ${lines.length} held` : undefined}>
      {error && <p role="alert" className="mb-2 text-sm text-you">Could not load custody. {error}</p>}
      <ul className="grid gap-3 text-sm">
        {lines.map((line) => (
          <li key={line.resource} className="min-w-0 break-words">
            <p className="flex flex-wrap items-baseline gap-x-2">
              <b>{line.resource}</b>
              {line.host && <span className="text-xs text-muted-foreground">{line.host}</span>}
              {line.retired && <span className="text-xs text-muted-foreground">retired</span>}
            </p>
            {line.holder ? (
              <p className={cn(line.holder.over && 'text-you')}>
                Held by <Holder m={m} repo={repo} entry={line.holder}> · <span className="tabular-nums">{line.holder.held}</span>{line.holder.over && ' · past its limit'}</Holder>
              </p>
            ) : <p className="text-muted-foreground">Free</p>}
            {line.queue.length > 0 && (
              <ol aria-label={`${line.resource} queue`} className="mt-1 ml-5 grid list-decimal gap-1 text-muted-foreground">
                {line.queue.map((entry) => <li key={entry.issue ?? 'operator'}><Holder m={m} repo={repo} entry={entry} /></li>)}
              </ol>
            )}
          </li>
        ))}
      </ul>
    </Panel>
  )
}
