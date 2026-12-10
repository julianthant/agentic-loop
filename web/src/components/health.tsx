import type { ReactNode } from 'react'
import { Mark, Pop, cn } from './ui.tsx'
import { OctagonX } from 'lucide-react'
import { chipOf, type ChipState } from '../lib/health.ts'

type Chip = NonNullable<ReturnType<typeof chipOf>>

const TONE: Record<ChipState, string> = { pass: 'text-done', red: 'text-you', running: 'text-run', breaker: 'text-you', unavailable: 'text-muted-foreground' }
const MARK: Record<ChipState, ReactNode> = {
  pass: <Mark kind="done" />, red: <OctagonX aria-hidden className="size-3.5" />, running: <Mark kind="run" />,
  breaker: <OctagonX aria-hidden className="size-3.5" />, unavailable: <Mark kind="held" />,
}

export function HealthChip({ repo, chip }: { repo: string; chip: Chip | null }) {
  if (!chip) return null
  const sha = chip.sha?.slice(0, 7)
  return (
    <Pop side="bottom" trigger={
      <button type="button" title={chip.detail} aria-label={`Full suite ${chip.word}${sha ? ` at ${sha}` : ''}. ${chip.detail}`}
        className="inline-flex items-center gap-1.5 rounded-lg border bg-card px-2.5 py-1 text-[13px] font-medium transition-colors hover:bg-accent">
        <span className={cn('inline-flex items-center gap-1.5', TONE[chip.state])}>{MARK[chip.state]}{chip.word}</span>
        {sha && <span className="font-mono text-xs text-muted-foreground">{sha}</span>}
      </button>
    }>
      <div className="grid min-w-0 gap-1.5 break-words">
        <p><b className={TONE[chip.state]}>{chip.word}</b> <span className="text-muted-foreground">Full suite{chip.when ? ` · ${chip.when}` : ''}</span></p>
        <p>{chip.detail}</p>
        {chip.tickets.length > 0 && (
          <p className="flex flex-wrap gap-x-2">
            {chip.tickets.map((n) => <a key={n} className="underline underline-offset-2" href={`https://github.com/${repo}/issues/${n}`}>#{n}</a>)}
          </p>
        )}
        {chip.sha && <a className="font-mono underline underline-offset-2" href={`https://github.com/${repo}/commit/${chip.sha}`}>Run on {sha}</a>}
      </div>
    </Pop>
  )
}
