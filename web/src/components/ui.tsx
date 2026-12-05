// Shared pieces: the state mark, legend, status bar, panel frame and the popover and tabs primitives.
import { Check, Minus, X } from 'lucide-react'
import { Popover as P, Tabs as T } from 'radix-ui'
import type { ReactNode } from 'react'
import { KIND_LABEL, KINDS, type Kind, type Tally } from '../lib/roadmap.ts'

export const cn = (...names: (string | false | null | undefined)[]) => names.filter(Boolean).join(' ')

// One ticket's state. Shape carries it as well as colour: solid = in progress, "!" = needs you,
// x = blocked, dash on a dashed box = held, hollow = available, check = done.
export function Mark({ kind, className }: { kind: Kind | 'done'; className?: string }) {
  return (
    <span aria-hidden className={cn('inline-grid size-4 shrink-0 place-items-center rounded-[4px] border-[1.5px] text-xs leading-none font-extrabold',
      kind === 'run' && 'border-run bg-run', kind === 'you' && 'border-you bg-you text-[#1a1205]', kind === 'blk' && 'border-blk bg-blk-bg text-blk',
      kind === 'held' && 'border-dashed border-faint text-muted-foreground', kind === 'ready' && 'border-faint',
      kind === 'done' && 'border-done bg-done-bg text-done', className)}>
      {kind === 'you' && '!'}
      {kind === 'blk' && <X className="size-3" strokeWidth={3} />}
      {kind === 'held' && <Minus className="size-3" strokeWidth={3} />}
      {kind === 'done' && <Check className="size-3" strokeWidth={3} />}
    </span>
  )
}

export function Legend({ className }: { className?: string }) {
  return (
    <ul aria-label="Legend" className={cn('flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs text-muted-foreground', className)}>
      {KINDS.map((k) => <li key={k} className="inline-flex items-center gap-1.5"><Mark kind={k} />{KIND_LABEL[k]}</li>)}
      <li className="inline-flex items-center gap-1.5"><Closed n={3} />closed in that wave</li>
    </ul>
  )
}

// A count of closed tickets: the number and a drawn check, in the done colour.
export function Closed({ n, label }: { n: number; label?: string }) {
  return <span aria-label={label} className="inline-flex items-center gap-0.5 text-xs font-semibold text-done">{n}<Check aria-hidden className="size-3.5" strokeWidth={2.5} /></span>
}

export function StatusBadge({ kind }: { kind: Kind | 'done' }) {
  return (
    <span className={cn('inline-flex h-6 items-center gap-1.5 rounded-md px-2 text-xs font-semibold',
      kind === 'run' && 'bg-run-bg text-run', kind === 'you' && 'bg-you-bg text-you', kind === 'blk' && 'bg-blk-bg text-blk',
      (kind === 'ready' || kind === 'held') && 'bg-accent text-muted-foreground', kind === 'done' && 'bg-done-bg text-done')}>
      <Mark kind={kind} className="size-3.5" />{kind === 'done' ? 'Done' : KIND_LABEL[kind]}
    </span>
  )
}

// Stacked bar of closed and open work by state, with a marked count for each part below it.
export function StatusBar({ t, closed }: { t: Tally; closed: number }) {
  const seg: [Kind | 'done', number, string][] = [['done', closed, 'bg-done'], ['run', t.run, 'bg-run'], ['you', t.you, 'bg-you'],
    ['blk', t.blk, 'bg-blk'], ['ready', t.ready, 'bg-faint/70'], ['held', t.held, 'bg-faint/35']]
  const parts = seg.filter(([, n]) => n > 0)
  return (
    <div className="grid gap-2">
      <div aria-hidden className="flex h-2.5 w-full gap-0.5 overflow-hidden rounded-full bg-muted">
        {parts.map(([k, n, c]) => <span key={k} className={c} style={{ flexGrow: n, flexBasis: 0, minWidth: 4 }} />)}
      </div>
      {parts.length ? (
        <ul className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
          {parts.map(([k, n]) => <li key={k} className="inline-flex items-center gap-1.5"><Mark kind={k} className="size-3.5" /><b className="font-semibold text-foreground">{n}</b>{k === 'done' ? 'closed' : KIND_LABEL[k].toLowerCase()}</li>)}
        </ul>
      ) : <p className="text-xs text-muted-foreground">No issues yet</p>}
    </div>
  )
}

export function Heading({ id, children }: { id?: string; children: ReactNode }) {
  return <h2 id={id} className="text-base font-bold tracking-[-0.01em]">{children}</h2>
}

export function Panel({ title, meta, right, children, className, id }: {
  title: ReactNode; meta?: ReactNode; right?: ReactNode; children: ReactNode; className?: string; id: string
}) {
  return (
    <section aria-labelledby={id} className={cn('min-w-0 rounded-xl border bg-card p-5', className)}>
      <div className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <Heading id={id}>{title}</Heading>
        {meta && <span className="text-xs text-muted-foreground">{meta}</span>}
        {right && <div className="ml-auto flex flex-wrap items-center gap-3 text-xs text-muted-foreground">{right}</div>}
      </div>
      {children}
    </section>
  )
}

export function Section({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="grid gap-1 border-t pt-2"><h4 className="text-xs font-medium text-muted-foreground">{title}</h4>{children}</div>
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="py-1.5 text-[13px] text-muted-foreground">{children}</p>
}

// A trigger that opens details in a popover; the trigger keeps its own accessible name.
export function Pop({ trigger, children, side }: { trigger: ReactNode; children: ReactNode; side?: 'left' | 'bottom' }) {
  return (
    <P.Root>
      <P.Trigger asChild>{trigger}</P.Trigger>
      <P.Portal>
        <P.Content side={side ?? 'bottom'} align="start" sideOffset={6} collisionPadding={12}
          className="pop z-50 grid w-[min(380px,calc(100vw-24px))] gap-3 rounded-xl border bg-popover p-4 text-sm shadow-[0_12px_32px_-8px_rgb(0_0_0/0.6)]">
          {children}
        </P.Content>
      </P.Portal>
    </P.Root>
  )
}

export function Tabs({ tabs }: { tabs: { value: string; label: string; content: ReactNode }[] }) {
  return (
    <T.Root defaultValue={tabs[0].value} className="grid gap-4">
      <T.List aria-label="Sections" className="sticky top-0 z-20 grid auto-cols-fr grid-flow-col gap-1 rounded-[10px] border bg-card p-1">
        {tabs.map((t) => (
          <T.Trigger key={t.value} value={t.value}
            className="rounded-md px-2 py-2 text-sm font-medium text-muted-foreground data-[state=active]:bg-accent data-[state=active]:text-foreground">
            {t.label}
          </T.Trigger>
        ))}
      </T.List>
      {tabs.map((t) => <T.Content key={t.value} value={t.value} className="grid gap-4">{t.content}</T.Content>)}
    </T.Root>
  )
}

// A small switch between views inside one card.
export function Views({ label, views }: { label: string; views: { value: string; label: string; content: ReactNode }[] }) {
  return (
    <T.Root defaultValue={views[0].value} className="grid gap-2">
      <T.List aria-label={label} className="inline-flex justify-self-start gap-0.5 rounded-md border bg-background p-0.5">
        {views.map((v) => (
          <T.Trigger key={v.value} value={v.value}
            className="rounded px-2.5 py-1 text-xs font-medium text-muted-foreground data-[state=active]:bg-accent data-[state=active]:text-foreground">
            {v.label}
          </T.Trigger>
        ))}
      </T.List>
      {views.map((v) => <T.Content key={v.value} value={v.value}>{v.content}</T.Content>)}
    </T.Root>
  )
}

export const rowButton = 'grid w-full grid-cols-[16px_minmax(0,1fr)_auto] items-center gap-x-2.5 rounded-md px-1.5 py-1.5 text-left hover:bg-accent/70 data-[state=open]:bg-accent'
