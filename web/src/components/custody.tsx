import { Panel, cn } from './ui.tsx'
import type { custodyLines } from '../lib/panels.ts'

type Line = ReturnType<typeof custodyLines>[number]
type Who = Line['queue'][number]

const who = (repo: string, entry: Who) => entry.issue === null ? (
  <>Operator · {entry.reason}</>
) : (
  <>
    <a className="hover:underline" href={`https://github.com/${repo}/issues/${entry.issue}`}>#{entry.issue}</a>
    {entry.title && <> {entry.title}</>}
  </>
)

export function CustodyPanel({ repo, lines, error }: { repo: string; lines: Line[]; error?: string }) {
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
                Held by {who(repo, line.holder)} · <span className="tabular-nums">{line.holder.held}</span>
                {line.holder.over && ' · past its limit'}
              </p>
            ) : <p className="text-muted-foreground">Free</p>}
            {line.queue.length > 0 && (
              <ol aria-label={`${line.resource} queue`} className="ml-5 list-decimal text-muted-foreground">
                {line.queue.map((entry) => <li key={entry.issue ?? 'operator'}>{who(repo, entry)}</li>)}
              </ol>
            )}
          </li>
        ))}
      </ul>
    </Panel>
  )
}
