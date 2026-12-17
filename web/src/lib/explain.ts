import { isTicket, type Ref, type Row } from './model.ts'

export type Explanation = { title: string; bullets: string[] }
type Context = { stale?: string | null }

const MOST = 3
const LONGEST = 220
const AREA = /^[a-z0-9][\w.-]*(?:\s*\/\s*[\w.-]+)*:\s+(?=\S)/
const LANE = /^[a-z0-9][\w.-]*\s*\/\s*([\w.-]+)$/
const FIELD = /^(?:[-*]\s+)?[*_]{0,2}(summary|plain summary|in plain language|tl;?dr|outcome|work|tasks|expected|acceptance|done when|stop when|owned paths|always allowed[^:]*|branch|checks|skills|milestone|parent|blocked by|do not touch|tier|kind|gate|now|notes|merged|rules|evidence|full list|spec|design and ruling|planner decisions|planning notes|constraints|coder|reviewer|public repository rule)[*_]{0,2}\s*:[*_]{0,2}\s*(.*)$/i
const SUMMARY = ['summary', 'plain summary', 'in plain language', 'tldr']
const PURPOSE = ['outcome', 'goal', 'purpose', 'problem', 'symptom', 'intro']
const WORK = ['work', 'tasks', 'expected', 'what to build', 'solution', 'output']
const ACCEPTANCE = ['acceptance', 'acceptance criteria', 'done when']
const BACKGROUND = /^(?:today|currently|found|seen|note|notes|this follows|follows|screenshots?|evidence|plan and evidence|plan|see|reported|source|the sub-issues)\b|\bsub-issues of this feature\b/i
const CHECK_ONLY = /^(?:an? |the |add |update )?(?:focused |failing |regression |existing |unit )*(?:tests?|checks?|readme|changelog|docs|documentation|pr body)\b|^(?:post|every sub-issue|status may)\b|\bposted on #/i
const FILE_PATH = /(?:^|[\s(])(?:~|\.{1,2})?\/?[\w.@*-]+(?:\/[\w.@*-]+)*\/(?:[\w.@*-]+\.[a-z]{1,5}\b|(?=[\s,.;)]|$))|\.[a-z]{1,4}:\d+/i
const LOG = /\b\d{4}-\d\d-\d\dT\d\d:|\b[0-9a-f]{12,}\b|^\s*at \S+ \(|^(?:\w*Error|Traceback|npm ERR!)\b/
const SENTENCE_END = /(?<=[.!?][)"'”]*)(?<!\b(?:e\.g|i\.e|vs|cf|no|approx)\.)\s+(?=[^\sa-z])/
const CLAUSE_END = /[;:—]\s|,\s(?:so|because|which|while|and|but)\s|,\s/g
const SMALL = new Set(['the', 'and', 'for', 'with', 'that', 'this', 'from', 'into', 'are', 'was', 'its', 'has', 'have', 'each', 'when', 'than', 'then', 'not', 'one', 'can'])

const capital = (text: string) => (/^[a-z][a-z'’-]*(?=[\s,.:;!?]|$)/.test(text) ? text[0].toUpperCase() + text.slice(1) : text)

export function readableTitle(title: string) {
  const plain = title.replaceAll('`', '').trim()
  const lane = LANE.exec(plain)
  return capital(lane ? lane[1].replace(/[-_]+/g, ' ') : plain.replace(AREA, ''))
}

function sectionsOf(body: string) {
  const text = body.replace(/\r\n?/g, '\n').replace(/<!--[\s\S]*?(?:-->|$)/g, '').replace(/<details\b[\s\S]*?(?:<\/details>|$)/gi, '')
    .replace(/^\s*(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:\n\s*\1[^\n]*|$(?![\s\S]))/gm, '\n')
  const sections = new Map<string, string[]>()
  let name = 'intro'
  const add = (line: string) => sections.set(name, [...(sections.get(name) ?? []), line])
  for (const line of text.split('\n')) {
    const heading = /^\s*#{1,6}\s+(.*?)[\s#:]*$/.exec(line)
    const field = heading ? null : FIELD.exec(line)
    if (heading) name = heading[1].toLowerCase()
    else if (field) {
      name = field[1].toLowerCase().replace(';', '')
      add(field[2])
    } else if (!/^\s*(?:>|\||!\[)/.test(line)) add(line)
  }
  return sections
}

const unitsOf = (lines: string[] = []) => lines.join('\n').split(/\n\s*\n|\n(?=\s*(?:[-*•]|\d+[.)])\s)/)
  .map((block) => block.replace(/^\s*(?:[-*•]|\d+[.)])\s+(?:\[[ xX]\]\s*)?/, '')).map(clean).filter(Boolean)

function clean(text: string) {
  return text.replaceAll('`', '').replace(/~{2}[\s\S]*?~{2}/g, '').replace(/!\[[^\]]*\]\([^)]*\)/g, '').replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/\((?:seam|evidence)\s*:[^()]*(?:\([^()]*\)[^()]*)*\)/gi, '').replace(/\((?:check|test|tests|evidence)\)/gi, '')
    .replace(/\([^()]*\)/g, (part) => (FILE_PATH.test(part.slice(1, -1)) || /https?:/.test(part) ? '' : part))
    .replace(/https?:\/\/\S+/g, '').replace(/(\*\*|__)(.+?)\1/g, '$2')
    .replace(/\s+/g, ' ').replace(/\s+([.,;:!?])/g, '$1').replace(/^[.,;:\s]+(?=\s)/, '').trim()
}

const wordsOf = (text: string) => new Set((text.toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? [])
  .filter((word) => word.length > 2 && !SMALL.has(word)).map((word) => word.replace(/(?:ing|ed|es|s)$/, '')))

function repeats(text: string, other: string) {
  const [a, b] = [wordsOf(text), wordsOf(other)]
  const shared = [...a].filter((word) => b.has(word)).length
  return shared > 0 && (shared / a.size >= 0.75 || (shared / b.size >= 0.8 && (b.size > 3 || a.size < 2 * b.size)))
}

function shorten(text: string) {
  if (text.length <= LONGEST) return text
  const cuts = [...text.matchAll(CLAUSE_END)].map((found) => found.index).filter((at) => at > LONGEST / 3 && at < LONGEST)
  const at = cuts.at(-1) ?? text.lastIndexOf(' ', LONGEST - 1)
  return `${text.slice(0, at > 0 ? at : LONGEST)}…`
}

const usable = (text: string) => text.length > 8 && /\s/.test(text) && !text.endsWith(':') && !FILE_PATH.test(text) && !LOG.test(text) && !BACKGROUND.test(text)
const sentencesOf = (unit: string) => unit.split(SENTENCE_END).map((text) => text.trim())
const ended = (text: string) => (/[\p{L}\p{N})]$/u.test(text) ? `${text}.` : text)
const firstOf = (unit: string) => sentencesOf(unit).slice(0, 1)

const missingText = (body: string | null | undefined) =>
  body?.trim() ? 'The issue does not describe the work beyond its title.' : 'The issue has no description yet.'

export function explain(row: Pick<Row, 'title' | 'body' | 'contract'>, { stale }: Context = {}): Explanation {
  const title = readableTitle(row.title)
  const room = stale ? MOST - 1 : MOST
  const sections = sectionsOf(row.body ?? '')
  const units = (names: string[]) => names.flatMap((name) => unitsOf(sections.get(name)))
  const bullets: string[] = []
  const take = (candidates: string[], limit: number) => {
    for (const text of candidates.sort((a, b) => +(a.length > LONGEST) - +(b.length > LONGEST))) {
      if (bullets.length >= Math.min(limit, room)) return
      if (usable(text) && ![title, ...bullets].some((said) => repeats(text, said))) bullets.push(ended(capital(shorten(text))))
    }
  }
  bullets.push(...(row.contract?.summary ?? []).map(clean).filter(Boolean).slice(0, room).map((text) => ended(capital(text))))
  if (!bullets.length) take(units(SUMMARY).flatMap(sentencesOf), MOST)
  if (!bullets.length) {
    const work = [...units(WORK), ...units(ACCEPTANCE)].flatMap(firstOf)
    const purpose = units(PURPOSE)
    take(purpose.flatMap(firstOf).slice(0, 1), 1)
    take(work.filter((text) => !CHECK_ONLY.test(text)), MOST)
    if (bullets.length < 2) take(purpose.flatMap(firstOf), MOST)
    if (!bullets.length) take([...purpose.flatMap(sentencesOf), ...work], MOST)
  }
  if (!bullets.length) bullets.push(missingText(row.body))
  if (stale) bullets.push(`This may be out of date. The issue was last read at ${stale}.`)
  return { title, bullets }
}

export type Placement = { key: string; rank: number; title: string; reason: string; url: string | null; repair: boolean; standalone?: boolean }

const PLACES = ['elsewhere', 'standalone', 'closed', 'wrong-type', 'unknown', 'unclassified', 'unread']

export function standaloneTitle(row: Row) {
  const raw = row.title.replaceAll('`', '').trim()
  const lane = /^([\w.-]+)\s*\/\s*([\w.-]+)(?::|$)/.exec(raw)
  if (!lane) return readableTitle(raw) || `Issue #${row.number}`
  const name = (text: string) => capital(text.replace(/[-_]+/g, ' ').replace(/\bci\b/gi, 'CI'))
  return `${name(lane[1])} · ${name(lane[2])}`
}

export function placementOf(row: Row, repo: string, find: (ref: Ref) => Row | undefined): Placement | null {
  const { contract, parent } = row
  const held = parent ? find(parent) : undefined
  const project = parent?.repository?.nameWithOwner ?? repo
  const local = project.toLowerCase() === repo.toLowerCase()
  const name = parent && `${local ? '' : project}#${parent.number}`
  const place = (kind: string, title: string, reason: string, stale = false): Placement => {
    const said = stale ? 'The issue data is out of date, so this may already be fixed.' : reason
    const linked = name && !['standalone', 'unclassified'].includes(kind)
    return {
      key: [kind, linked && name.toLowerCase(), said].filter(Boolean).join('|'), rank: PLACES.indexOf(kind), title: stale ? `${title}, last known` : title, reason: said,
      url: linked ? held?.html_url ?? `https://github.com/${project}/issues/${parent!.number}` : null, repair: !['elsewhere', 'standalone'].includes(kind),
    }
  }
  if (!contract) return held && local && !isTicket(held) ? null : place('unread', 'Not classified yet', 'Tracking has not classified this ticket.')
  const unsure = (field: string) => contract.findings.some((found) => found.field === field && found.code !== 'drift' && !found.conclusive)
  if (contract.record === 'unclassified') return place('unclassified', 'Unclassified', 'Set the issue type to Task, Bug or Feature.', unsure('Type'))
  const single = (reason = '', stale = false) => ({
    ...place('standalone', standaloneTitle(row), reason, stale), key: `standalone|${row.number}`,
    url: row.html_url ?? null, standalone: true, repair: stale || !!reason,
  })
  if (contract.record === 'standalone') return single()
  const stale = unsure('Parent')
  switch (contract.parent.status) {
    case 'ok':
      return held && local ? null : place('elsewhere', held ? readableTitle(held.title) : `Parent ${name}`, local ? 'This parent is not in the issue list.' : `In ${project}.`)
    case 'closed': return place('closed', `Parent ${name} is closed`, 'Reopen it or link an open Feature.', stale)
    case 'wrong-type': return place('wrong-type', `Parent ${name} is not a Feature`, 'Link a Feature or a coordination record.', stale)
    case 'unknown':
      return name ? place('unknown', `Parent ${name} is not confirmed`, 'Tracking does not hold this issue, so its type is unknown.')
        : place('unknown', 'Parent not read yet', 'Tracking has not read the links of this issue.')
    default: {
      const refused = contract.findings.find((found) => found.field === 'Standalone')?.message
      return single(refused ? `${capital(refused)}.` : '', stale)
    }
  }
}

export function groupRows(list: Row[], placementOf: (row: Row) => Placement | null) {
  const groups = new Map<string, { placement: Placement; rows: Row[] }>()
  for (const row of list) {
    const placement = placementOf(row)
    if (placement) groups.set(placement.key, { placement, rows: [...(groups.get(placement.key)?.rows ?? []), row] })
  }
  return [...groups.values()].sort((a, b) => a.placement.rank - b.placement.rank)
}
