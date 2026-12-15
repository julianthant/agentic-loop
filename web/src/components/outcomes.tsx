import { useState } from 'react'
import { Empty, Region, card, cn } from './ui.tsx'
import { outcomeLines, type Outcome, type OutcomeWindow } from '../lib/outcomes.ts'

const WINDOWS: OutcomeWindow[] = [7, 30]
const head = 'py-2 pr-3 font-medium'
const number = 'py-2 pr-3 text-right tabular-nums'

export function OutcomesPanel({ outcomes, error, now }: { outcomes: Outcome[] | undefined; error?: string; now: number }) {
  const [days, setDays] = useState<OutcomeWindow>(7)
  const { closed, lines } = outcomeLines(outcomes ?? [], days, now)
  const picker = (
    <div role="group" aria-label="Window" className="flex gap-1 rounded-lg border p-0.5">
      {WINDOWS.map((window) => (
        <button key={window} type="button" aria-pressed={window === days} onClick={() => setDays(window)}
          className={cn('rounded-md px-2.5 py-1 font-medium transition-colors', window === days ? 'bg-accent text-foreground' : 'hover:bg-accent/50 hover:text-foreground')}>
          {window} days
        </button>
      ))}
    </div>
  )
  return (
    <Region id="h-outcomes" title="Outcomes" meta={outcomes ? `${closed} ${closed === 1 ? 'ticket' : 'tickets'} closed${lines.length ? ' · medians per ticket' : ''}` : undefined} right={picker}>
      <div className={card}>
      {error && <p role="alert" className="mb-2 text-sm text-you">Could not load outcomes. {error}</p>}
      {!outcomes ? !error && <p role="status" className="text-sm text-muted-foreground">Loading outcomes…</p>
        : !lines.length ? <Empty>No ticket a coder worked on closed in the last {days} days.</Empty>
        : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[600px] border-collapse text-[13px]">
              <caption className="sr-only">Closed tickets by tier and final coder route, last {days} days, with medians per ticket</caption>
              <thead><tr className="border-b text-left text-xs text-muted-foreground">
                <th scope="col" className={head}>Tier</th><th scope="col" className={head}>Final route</th>
                <th scope="col" className={cn(head, 'text-right')}>Closed</th>
                <th scope="col" className={cn(head, 'text-right')}>Red CI rounds</th>
                <th scope="col" className={cn(head, 'text-right')}>FIX verdicts</th>
                <th scope="col" className={cn(head, 'pr-0 text-right')}>First session to close</th>
              </tr></thead>
              <tbody>
                {lines.map((line) => (
                  <tr key={`${line.tier} ${line.route}`} className="border-b last:border-b-0">
                    <th scope="row" className={cn('py-2 pr-3 text-left font-medium', line.tier === 'no tier' && 'font-normal text-muted-foreground')}>{line.tier}</th>
                    <td className="whitespace-nowrap py-2 pr-3 font-mono text-xs">{line.route}</td>
                    <td className={number}>{line.closed}</td>
                    <td className={number}>{line.ci}</td>
                    <td className={number}>{line.fixes}</td>
                    <td className={cn(number, 'pr-0')}>{line.time}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Region>
  )
}
