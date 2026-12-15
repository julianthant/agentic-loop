export type ActionFailure = { status: number | null; message: string; next: string; detail: string }
export type Reply = { ok: true; body: unknown } | { ok: false; failure: ActionFailure }
export type ActionToast = ActionFailure & { id: number; count: number }
type ToastEvent = { type: 'failed'; failure: ActionFailure; at: number } | { type: 'succeeded' } | { type: 'dismissed' }

const DETAIL_LIMIT = 240
const short = (text: string) => (text.length > DETAIL_LIMIT ? `${text.slice(0, DETAIL_LIMIT - 1)}…` : text)
const plain = (text: string) => text.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim()

function advice(status: number | null): Pick<ActionFailure, 'message' | 'next'> {
  if (status == null) return { message: 'Could not reach the Fleet server to check the loop.', next: 'Check that the Fleet server is running, then try again.' }
  if (status >= 500) return { message: 'The Fleet server had a problem checking the loop.', next: 'Try again in a minute. If it keeps failing, look at the Fleet server log.' }
  if (status === 409 || status === 429) return { message: 'A loop check is already in progress.', next: 'Wait for it to finish, then try again.' }
  if (status >= 400) return { message: 'The Fleet server refused the loop check.', next: 'Reload the page, then try again.' }
  return { message: 'The loop check answered with something the page could not read.', next: 'Reload the page, then try again.' }
}

const failure = (status: number | null, detail: string): Reply => ({ ok: false, failure: { status, ...advice(status), detail: short(detail) } })

export function readReply(path: string, status: number, contentType: string, text: string): Reply {
  const type = contentType.split(';')[0].trim() || 'no content type'
  const answered = `${path} answered ${status}`
  if (!text.trim()) return failure(status, `${answered} with an empty body`)
  let body: unknown
  try {
    body = JSON.parse(text)
  } catch {
    return failure(status, `${answered}; the ${type} body could not be read (${text.length} bytes)`)
  }
  if (status >= 200 && status < 300) return body && typeof body === 'object' ? { ok: true, body } : failure(status, `${answered}; the body could not be read`)
  const error = (body as { error?: unknown } | null)?.error
  return failure(status, typeof error === 'string' && plain(error) ? `${answered}: ${plain(error)}` : answered)
}

export function unreachable(path: string, error: unknown): ActionFailure {
  const reason = error instanceof Error ? error.name : 'Error'
  return { status: null, ...advice(null), detail: short(`${path} did not answer (${reason})`) }
}

export function actionToast(toast: ActionToast | null, event: ToastEvent): ActionToast | null {
  if (event.type !== 'failed') return null
  return { ...event.failure, id: event.at, count: (toast?.count ?? 0) + 1 }
}
