import type { ReactNode } from 'react'
import type { Model } from '../lib/roadmap.ts'
import { TicketName } from './details.tsx'
import { Panel, cn } from './ui.tsx'
import { custodyView, type custodyLines } from '../lib/panels.ts'

type Line = ReturnType<typeof custodyLines>[number]
type Who = Line['queue'][number]

function Holder({ m, repo, entry, children }: { m: Model | null; repo: string; entry: Who; children?: ReactNode }) {
  if (entry.issue === null) return <>Operator · {entry.reason}{children}</>
  const row = m?.by.get(entry.issue)
  return (
    <>
      <a className="hover:underline" href={`https://github.com/${repo}/issues/${entry.issue}`}>#{entry.issue}</a>{children}
      <span className="block">{m && row ? <TicketName row={row} /> : entry.title}</span>
    </>
  )
}

const named = (line: Line) => [line.resource, line.host && `on ${line.host}`, line.retired && 'retired'].filter(Boolean).join(' ')

export function CustodyChip({ lines }: { lines: Line[] }) {
  if (!lines.length) return null
  const names = lines.map((line) => line.resource)
  const shown = names.length > 3 ? `${names.slice(0, 2).join(', ')} and ${names.length - 2} more` : names.join(', ')
  return (
    <span title={lines.map(named).join(' · ')} className="inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs text-muted-foreground">
      <span aria-hidden className="size-1.5 rounded-full bg-done" />Custody: {shown} free
    </span>
  )
}

export function CustodyPanel({ m, repo, lines, error }: { m: Model | null; repo: string; lines: Line[]; error?: string }) {
  if (!error && lines.length === 0) return null
  const { busy, free } = custodyView(lines)
  return (
    <Panel id="h-custody" title="Custody" meta={lines.length ? `${lines.filter((l) => l.holder).length} / ${lines.length} held` : undefined}>
      {error && <p role="alert" className="mb-2 text-sm text-blk">Could not load custody. {error}</p>}
      <ul className="grid gap-3 text-sm">
        {busy.map((line) => (
          <li key={line.resource} className="min-w-0 break-words">
            <p className="flex flex-wrap items-baseline gap-x-2">
              <b>{line.resource}</b>
              {line.host && <span className="text-xs text-muted-foreground">{line.host}</span>}
              {line.retired && <span className="text-xs text-muted-foreground">retired</span>}
            </p>
            {line.holder ? (
              <p className={cn(line.holder.over && 'text-blk')}>
                Held by <Holder m={m} repo={repo} entry={line.holder}> · <span className="tabular-nums">{line.holder.held}</span>{line.holder.over && ' · past its limit'}</Holder>
              </p>
            ) : <p className="text-muted-foreground">Free, with a queue</p>}
            {line.queue.length > 0 && (
              <ol aria-label={`${line.resource} queue`} className="mt-1 ml-5 grid list-decimal gap-1 text-muted-foreground">
                {line.queue.map((entry) => <li key={entry.issue ?? 'operator'}><Holder m={m} repo={repo} entry={entry} /></li>)}
              </ol>
            )}
          </li>
        ))}
        {free.length > 0 && <li className="text-[13px] text-muted-foreground">Free: {free.map(named).join(' · ')}</li>}
      </ul>
    </Panel>
  )
}
