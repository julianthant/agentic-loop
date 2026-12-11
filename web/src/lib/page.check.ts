import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'

const src = new URL('../', import.meta.url)
const page = readdirSync(src, { recursive: true, encoding: 'utf8' })
  .filter((file) => file.endsWith('.tsx'))
  .map((file) => readFileSync(new URL(file, src), 'utf8')).join('\n')

for (const gone of [/WSL test slots/i, /\bStrays\b/i, /Needs a decision/i]) assert.doesNotMatch(page, gone)
for (const gone of [/Loop events/, /No events yet/, /<summary[^>]*>Waiting/, /Development health/]) assert.doesNotMatch(page, gone)
console.log('page ok')
