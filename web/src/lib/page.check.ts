import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'

const src = new URL('../', import.meta.url)
const page = readdirSync(src, { recursive: true, encoding: 'utf8' })
  .filter((file) => file.endsWith('.tsx'))
  .map((file) => readFileSync(new URL(file, src), 'utf8')).join('\n')

for (const gone of [/WSL test slots/i, /\bStrays\b/i, /Needs a decision/i]) assert.doesNotMatch(page, gone)
assert.match(page, /<details (?![^>]*\bopen\b)[^>]*>\s*<summary[^>]*>Waiting/, 'the Waiting section starts collapsed')
console.log('page ok')
