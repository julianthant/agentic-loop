export const percentClosed = (closed: number, total: number, open = 0) =>
  total > 0 ? Math.min(open > 0 ? 99 : 100, Math.floor((100 * closed) / total)) : 0

export function unlisted(names: string[] | undefined, listed: string[]) {
  const known = new Set(listed.map((name) => name.toLowerCase()))
  return (names ?? []).filter((name) => !known.has(name.toLowerCase()))
}

export const plural = (count: number, one: string, many = `${one}s`) => `${count} ${count === 1 ? one : many}`

const OPERATOR_LEAD = /^waiting on:\s*operator\s*[—–-]+\s*(?=\S)/i
const ASKED_IN = /\s*\(asked in msg_[0-9a-z]+\)/gi
const MESSAGE = /\bmsg_[0-9a-z]+\b/gi
const SESSION = /\bterm_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b/gi
const HASH = /\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)([0-9a-f]{7})[0-9a-f]{3,33}\b/g

export const readable = (text: string) =>
  text.replace(OPERATOR_LEAD, '').replace(ASKED_IN, '').replace(MESSAGE, 'a message').replace(SESSION, 'a worker session').replace(HASH, '$1')
