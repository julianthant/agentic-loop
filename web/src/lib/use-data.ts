import { useEffect, useState } from 'react'
import { apply, emptyStore, type Store } from './model.ts'

export type Feed = { projects: string[]; store: Store; live: boolean; error: string | null }

const get = async (path: string) => {
  const reply = await fetch(`/api/${path}`, { cache: 'no-store' })
  if (!reply.ok) throw new Error(`${path} answered ${reply.status}`)
  return (await reply.json()) as { data?: unknown } | Record<string, unknown>[]
}

// One read per project fills the page; the stream then changes it, so nothing needs a reload.
export function useFeed(): Feed {
  const [feed, setFeed] = useState<Feed>({ projects: [], store: emptyStore, live: false, error: null })
  useEffect(() => {
    let closed = false
    const patch = (name: string, repo: string | null, data: unknown, number?: number) =>
      setFeed((last) => ({ ...last, store: apply(last.store, name, repo, data, number) }))
    const load = async () => {
      try {
        const list = (await get('projects')) as { repository: string }[]
        const repos = list.map((p) => p.repository)
        setFeed((last) => ({ ...last, projects: repos, error: null }))
        for (const repo of repos) for (const name of ['issues', 'milestones']) {
          const sample = (await get(`${name}?repo=${encodeURIComponent(repo)}`)) as { data?: unknown }
          if (!closed) patch(name, repo, sample.data)
        }
      } catch (e) {
        if (!closed) setFeed((last) => ({ ...last, error: e instanceof Error ? e.message : String(e) }))
      }
    }
    const stream = new EventSource('/api/events')
    stream.onopen = () => setFeed((last) => ({ ...last, live: true }))
    stream.onerror = () => setFeed((last) => ({ ...last, live: false }))
    stream.addEventListener('reset', () => void load())
    for (const name of ['issues', 'milestones', 'card']) {
      stream.addEventListener(name, (event) => {
        const frame = JSON.parse((event as MessageEvent<string>).data) as { repository: string; number?: number; data: unknown }
        patch(name, frame.repository, frame.data, frame.number)
      })
    }
    return () => {
      closed = true
      stream.close()
    }
  }, [])
  return feed
}
