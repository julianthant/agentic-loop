import { useCallback, useEffect, useState } from 'react'
import { actionToast, readReply, unreachable, type ActionToast, type Reply } from './action.ts'
import { readRunner } from './health.ts'
import { apply, emptyStore, type Store } from './model.ts'
import { sampleMeta, type ProjectInfo, type SampleMeta } from './panels.ts'
import type { LiveLease } from './roadmap.ts'
import { openStream, type Source } from './stream.ts'

export type Feed = {
  projects: string[]; info: Record<string, ProjectInfo>; store: Store; leases: Record<string, LiveLease[]>; live: boolean
  error: string | null; errors: Record<string, string>; samples: Record<string, Record<string, SampleMeta>>
  check: (kind: 'loop') => Promise<void>
  toast: ActionToast | null; dismissToast: () => void
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e))
const get = async (path: string) => {
  const reply = await fetch(`/api/${path}`, { cache: 'no-store' })
  if (!reply.ok) throw new Error(`${path} answered ${reply.status}`)
  return (await reply.json()) as unknown
}
const sampleData = (body: unknown) => (body as { data?: unknown }).data

export function useFeed(): Feed {
  const [feed, setFeed] = useState<Omit<Feed, 'check' | 'toast' | 'dismissToast'>>({ projects: [], info: {}, store: emptyStore, leases: {}, live: false, error: null, errors: {}, samples: {} })
  useEffect(() => {
    let closed = false
    const patch = (name: string, repo: string | null, data: unknown, number?: number) =>
      setFeed((last) => {
        const key = name.replace('_check', '')
        const { [key]: _, ...errors } = last.errors
        if (name === 'leases') return repo && Array.isArray(data) ? { ...last, errors, leases: { ...last.leases, [repo]: data as LiveLease[] } } : last
        return { ...last, errors, store: apply(last.store, name, repo, data, number) }
      })
    const fail = (key: string, e: unknown) => !closed && setFeed((last) => ({ ...last, errors: { ...last.errors, [key]: message(e) } }))
    const read = async (key: string, path: string, name: string, repo: string | null, sample: boolean) => {
      try {
        const body = await get(path)
        if (closed) return
        patch(name, repo, sample ? sampleData(body) : body)
        if (sample && repo) setFeed((last) => ({ ...last, samples: { ...last.samples, [repo]: { ...last.samples[repo], [name]: sampleMeta(body) } } }))
      } catch (e) {
        fail(key, e)
      }
    }
    const runner = async (repo: string) => {
      try {
        const report = await readRunner(get, repo)
        if (!closed) patch('runner', repo, report)
      } catch (e) {
        fail('runner', e)
      }
    }
    let repos: string[] = []
    const load = async () => {
      try {
        const list = (await get('projects')) as ProjectInfo[]
        if (closed) return
        repos = list.map((p) => p.repository)
        setFeed((last) => ({ ...last, projects: list.map((p) => p.repository), info: Object.fromEntries(list.map((p) => [p.repository, p])), error: null }))
        const jobs = [read('loop', 'loop', 'loop', null, false), read('accounts', 'accounts', 'accounts', null, false), read('status', 'status', 'status', null, false)]
        for (const { repository: repo } of list) {
          const q = encodeURIComponent(repo)
          for (const name of ['issues', 'milestones', 'runs']) jobs.push(read(name, `${name}?repo=${q}`, name, repo, true))
          jobs.push(read('custody', `custody?repo=${q}`, 'custody', repo, false))
          jobs.push(read('leases', `leases?repo=${q}`, 'leases', repo, false))
          jobs.push(read('outcomes', `outcomes?repo=${q}`, 'outcomes', repo, false))
          jobs.push(runner(repo))
        }
        await Promise.all(jobs)
      } catch (e) {
        if (!closed) setFeed((last) => ({ ...last, error: message(e) }))
      }
    }
    const poll = setInterval(() => repos.forEach((repo) => {
      void read('custody', `custody?repo=${encodeURIComponent(repo)}`, 'custody', repo, false)
      void read('outcomes', `outcomes?repo=${encodeURIComponent(repo)}`, 'outcomes', repo, false)
      void runner(repo)
    }), 30_000)
    const stopStream = openStream({
      create: () => new EventSource('/api/events') as unknown as Source,
      names: ['issues', 'milestones', 'card', 'runs', 'leases', 'loop', 'accounts', 'loop_check', 'status'],
      onLive: (live) => setFeed((last) => ({ ...last, live })),
      onReset: () => void load(),
      onReopen: () => void load(),
      onFrame: (name, event) => {
        const frame = JSON.parse(event.data) as { repository: string | null; number?: number; data: unknown }
        patch(name, frame.repository, frame.data, frame.number)
      },
    })
    return () => {
      closed = true
      clearInterval(poll)
      stopStream()
    }
  }, [])
  const [toast, setToast] = useState<ActionToast | null>(null)
  const dismissToast = useCallback(() => setToast((last) => actionToast(last, { type: 'dismissed' })), [])
  const check = useCallback(async (kind: 'loop') => {
    const path = `${kind}/check`
    let reply: Reply
    try {
      const answer = await fetch(`/api/${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
      reply = readReply(path, answer.status, answer.headers.get('content-type') ?? '', await answer.text())
    } catch (e) {
      reply = { ok: false, failure: unreachable(path, e) }
    }
    if (!reply.ok) {
      const { failure } = reply
      console.warn(failure.detail)
      setToast((last) => actionToast(last, { type: 'failed', failure, at: Date.now() }))
      return
    }
    const { body } = reply
    setToast((last) => actionToast(last, { type: 'succeeded' }))
    setFeed((last) => {
      const { [kind]: _, ...errors } = last.errors
      return { ...last, errors, store: apply(last.store, kind, null, body) }
    })
  }, [])
  return { ...feed, check, toast, dismissToast }
}
