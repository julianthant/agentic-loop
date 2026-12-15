import { X } from 'lucide-react'
import { useEffect, useState } from 'react'
import type { ActionToast } from '../lib/action.ts'

const DISMISS_AFTER_MS = 8_000
export const RETURN_FOCUS_ID = 'check-loop'

export function Toast({ toast, onDismiss }: { toast: ActionToast | null; onDismiss: () => void }) {
  const [hovered, setHovered] = useState(false)
  const [focused, setFocused] = useState(false)
  const held = hovered || focused
  const id = toast?.id
  const close = () => {
    document.getElementById(RETURN_FOCUS_ID)?.focus({ preventScroll: true })
    onDismiss()
  }
  useEffect(() => {
    if (id == null || held) return
    const timer = setTimeout(onDismiss, DISMISS_AFTER_MS)
    return () => clearTimeout(timer)
  }, [id, held, onDismiss])
  useEffect(() => {
    if (id != null) return
    setHovered(false)
    setFocused(false)
  }, [id])
  return (
    <div role="status" aria-live="polite" aria-atomic="true"
      className="pointer-events-none fixed inset-x-3 bottom-3 z-50 flex justify-end sm:inset-x-auto sm:right-4 sm:bottom-4">
      {toast && (
        <div
          onMouseEnter={() => setHovered(true)} onMouseLeave={() => setHovered(false)}
          onFocus={() => setFocused(true)} onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setFocused(false) }}
          onKeyDown={(event) => { if (event.key === 'Escape') close() }}
          className="pointer-events-auto grid w-full grid-cols-[minmax(0,1fr)_auto] gap-x-2 rounded-xl border border-you/50 bg-popover p-3 text-sm shadow-[0_12px_32px_-8px_rgb(0_0_0/0.6)] sm:w-96">
          <div className="grid min-w-0 gap-1 break-words">
            <p className="font-medium text-you">{toast.message}{toast.count > 1 && <span className="font-normal text-muted-foreground"> · failed {toast.count} times</span>}</p>
            <p>{toast.next}</p>
            <p className="font-mono text-xs text-muted-foreground [overflow-wrap:anywhere]">{toast.detail}</p>
          </div>
          <button type="button" aria-label="Dismiss" onClick={close}
            className="grid size-8 place-items-center self-start rounded-md text-muted-foreground hover:bg-accent hover:text-foreground pointer-coarse:size-11">
            <X aria-hidden className="size-4" />
          </button>
        </div>
      )}
    </div>
  )
}
