import { Check, Clock, Minus, X } from 'lucide-react'
import { Popover as P, Tabs as T } from 'radix-ui'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { KINDS, KIND_LABEL, type Kind, type Tally } from '../lib/roadmap.ts'

export const cn = (...names: (string | false | null | undefined)[]) => names.filter(Boolean).join(' ')

export function Mark({ kind, className }: { kind: Kind | 'done'; className?: string }) {
  return (
    <span aria-hidden className={cn('inline-grid size-4 shrink-0 place-items-center rounded-[4px] border-[1.5px] text-xs leading-none font-extrabold',
      kind === 'run' && 'border-run bg-run', kind === 'you' && 'border-you bg-you text-[#1a1205]', kind === 'blk' && 'border-blk bg-blk-bg text-blk',
      kind === 'held' && 'border-dashed border-faint text-muted-foreground', kind === 'ready' && 'border-faint',
      kind === 'wait' && 'border-faint text-muted-foreground',
      kind === 'done' && 'border-done bg-done-bg text-done', className)}>
      {kind === 'you' && '!'}
      {kind === 'blk' && <X className="size-3" strokeWidth={3} />}
      {kind === 'wait' && <Clock className="size-2.5" strokeWidth={3} />}
      {kind === 'held' && <Minus className="size-3" strokeWidth={3} />}
      {kind === 'done' && <Check className="size-3" strokeWidth={3} />}
    </span>
  )
}

export const ticketTone: Record<Kind, string> = {
  run: 'border-run/50 bg-run-bg text-run',
  you: 'border-you/50 bg-you-bg text-you',
  blk: 'border-blk/50 bg-blk-bg text-blk',
  wait: 'border-dotted border-faint bg-muted text-foreground',
  held: 'border-dashed border-faint text-muted-foreground',
  ready: 'border-faint bg-card text-foreground',
}

export function Legend() {
  return (
    <ul aria-label="Legend" className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
      {KINDS.map(k => <li key={k} className="inline-flex items-center gap-1.5">
        <span aria-hidden className={cn('size-3 rounded border', ticketTone[k])} />{KIND_LABEL[k]}
      </li>)}
    </ul>
  )
}

export function StatusBadge({ kind, label }: { kind: Kind | 'done'; label?: string }) {
  return (
    <span className={cn('inline-flex h-6 items-center gap-1.5 rounded-md px-2 text-xs font-semibold',
      kind === 'run' && 'bg-run-bg text-run', kind === 'you' && 'bg-you-bg text-you', kind === 'blk' && 'bg-blk-bg text-blk',
      (kind === 'ready' || kind === 'held' || kind === 'wait') && 'bg-accent text-muted-foreground', kind === 'done' && 'bg-done-bg text-done')}>
      <Mark kind={kind} className="size-3.5" />{label ?? (kind === 'done' ? 'Done' : KIND_LABEL[kind])}
    </span>
  )
}

const barColor: Record<Kind, string> = {
  you: 'bg-you', run: 'bg-run', blk: 'bg-blk', wait: 'bg-muted-foreground', held: 'bg-faint/35', ready: 'bg-faint/70',
}

export function StatusBar({ t, closed }: { t: Tally; closed: number }) {
  const seg: [Kind | 'done', number, string][] = [['done', closed, 'bg-done'],
    ...KINDS.map((k): [Kind, number, string] => [k, t[k], barColor[k]])]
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

export const card = 'min-w-0 rounded-xl border bg-card p-5'

export function Heading({ id, sub, children }: { id?: string; sub?: boolean; children: ReactNode }) {
  return sub ? <h3 id={id} className="text-[15px] font-bold">{children}</h3> : <h2 id={id} className="text-base font-bold tracking-[-0.01em]">{children}</h2>
}

function Meta({ meta, right }: { meta?: ReactNode; right?: ReactNode }) {
  return (
    <>
      {meta && <span className="text-xs text-muted-foreground">{meta}</span>}
      {right && <div className="ml-auto flex flex-wrap items-center gap-3 text-xs text-muted-foreground">{right}</div>}
    </>
  )
}

export function Panel({ title, meta, right, children, className, id, sub }: {
  title: ReactNode; meta?: ReactNode; right?: ReactNode; children: ReactNode; className?: string; id: string; sub?: boolean
}) {
  return (
    <section aria-labelledby={id} className={cn(card, className)}>
      <div className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1.5"><Heading id={id} sub={sub}>{title}</Heading><Meta meta={meta} right={right} /></div>
      {children}
    </section>
  )
}

export function Region({ title, meta, right, children, id }: { title: ReactNode; meta?: ReactNode; right?: ReactNode; children: ReactNode; id: string }) {
  return (
    <section aria-labelledby={id} className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <h2 id={id} className="scroll-mt-16 text-lg font-bold tracking-[-0.015em]">{title}</h2><Meta meta={meta} right={right} />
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

export function Pop({ trigger, label, narrow, children }: { trigger: ReactNode; label?: string; narrow?: boolean; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const anchor = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    const node = anchor.current
    if (!open || !node) return
    const watch = new IntersectionObserver(([entry]) => { if (!entry.isIntersecting) setOpen(false) })
    watch.observe(node)
    return () => watch.disconnect()
  }, [open])
  return (
    <P.Root open={open} onOpenChange={setOpen}>
      <P.Trigger asChild ref={anchor}>{trigger}</P.Trigger>
      <P.Portal>
        <P.Content aria-label={label} side="bottom" align="start" sideOffset={6} collisionPadding={12} sticky="always"
          onCloseAutoFocus={(event) => { event.preventDefault(); anchor.current?.focus({ preventScroll: true }) }}
          className={cn('pop relative z-50 flex max-h-[min(var(--radix-popover-content-available-height),calc(100dvh-24px))] flex-col overflow-hidden rounded-xl border bg-popover text-sm shadow-[0_12px_32px_-8px_rgb(0_0_0/0.6)]',
            narrow ? 'w-[min(380px,calc(100vw-24px))]' : 'w-[min(440px,calc(100vw-24px))]')}>
          <P.Close aria-label="Close details" className="absolute top-2 right-2 z-10 grid size-8 place-items-center rounded-md bg-popover pointer-coarse:size-11 text-muted-foreground hover:bg-accent hover:text-foreground">
            <X aria-hidden className="size-4" />
          </P.Close>
          <div className="grid min-h-0 grid-cols-[minmax(0,1fr)] gap-3 overflow-y-auto overscroll-contain p-4 pr-12 pointer-coarse:pr-14">{children}</div>
        </P.Content>
      </P.Portal>
    </P.Root>
  )
}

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
