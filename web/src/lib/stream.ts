export type Source = {
  readyState: number
  onopen: (() => void) | null
  onerror: (() => void) | null
  addEventListener: (name: string, listener: (event: MessageEvent<string>) => void) => void
  close: () => void
}

type Timers = { set: (fn: () => void, ms: number) => unknown; clear: (id: unknown) => void }

type Options = {
  create: () => Source
  names: string[]
  onFrame: (name: string, event: MessageEvent<string>) => void
  onLive: (live: boolean) => void
  onReset: () => void
  onReopen: () => void
  timers?: Timers
}

const CLOSED = 2
export const RETRY_MIN = 1_000
export const RETRY_MAX = 30_000

export const retryDelay = (attempt: number) => Math.min(RETRY_MAX, RETRY_MIN * 2 ** attempt)

const realTimers: Timers = { set: (fn, ms) => setTimeout(fn, ms), clear: (id) => clearTimeout(id as ReturnType<typeof setTimeout>) }

export function openStream({ create, names, onFrame, onLive, onReset, onReopen, timers = realTimers }: Options): () => void {
  let stopped = false
  let source: Source | null = null
  let timer: unknown = null
  let attempt = 0
  let reopened = false
  const open = () => {
    timer = null
    const next = create()
    source = next
    next.onopen = () => {
      attempt = 0
      onLive(true)
      if (reopened) onReopen()
    }
    next.onerror = () => {
      onLive(false)
      if (stopped || next.readyState !== CLOSED || timer !== null) return
      next.close()
      reopened = true
      timer = timers.set(open, retryDelay(attempt++))
    }
    next.addEventListener('reset', onReset)
    for (const name of names) next.addEventListener(name, (event) => onFrame(name, event))
  }
  open()
  return () => {
    stopped = true
    if (timer !== null) timers.clear(timer)
    source?.close()
  }
}
