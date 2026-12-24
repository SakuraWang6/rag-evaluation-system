// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import App from './App'
import { localeStorageKey } from './i18n'
import { LocaleProvider } from './i18n/LocaleProvider'

let mount: HTMLDivElement
let root: Root
const emptyPage = { items: [], next_cursor: null }
const active = {
  job_id: 'job-a', status: 'queued', run_id: null, experiment: { experiment_id: 'Active evaluation' },
  updated_at: '2026-12-01T10:00:00Z',
}
const run = {
  run_id: 'run-a', experiment_id: 'Trial', display_name: 'Trial results', state: 'completed',
  adapter_id: 'worker', created_at: '2026-12-01T10:01:00Z',
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  mount = document.createElement('div')
  root = createRoot(mount)
  localStorage.setItem(localeStorageKey, 'zh-CN')
})

afterEach(async () => {
  await act(async () => root.unmount())
  localStorage.clear()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

type Routes = Record<string, (init?: RequestInit) => unknown>

async function renderApp(routes: Routes, hash = '#/runs') {
  history.replaceState(null, '', hash)
  const requests: string[] = []
  const defaults: Routes = {
    '/health': () => ({ status: 'ok', product_layer_enabled: false }),
    '/product/formal-datasets': () => ({ releases: [] }),
    '/systems': () => [], '/experiments': () => [],
    '/jobs': () => emptyPage, '/jobs/active': () => [], '/runs': () => emptyPage,
  }
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input))
    const path = url.pathname.replace(/^\/api\/v1/, '') + url.search
    requests.push(path)
    const respond = routes[path] ?? defaults[path]
    if (!respond) throw new Error('Unexpected request ' + path)
    const result = await respond(init)
    return result instanceof Response ? result : Response.json(result)
  })
  await act(async () => root.render(<LocaleProvider><App /></LocaleProvider>))
  return requests
}

async function tick(ms = 3000) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
}

it('discovers active jobs beyond page one, polls without catalogs and reads only the completed run', async () => {
  let live = true
  const requests = await renderApp({
    '/jobs/active': () => live ? [active] : [],
    '/jobs/job-a': () => ({ ...active, status: 'completed', run_id: run.run_id, updated_at: '2026-12-01T10:02:00Z' }),
    '/runs/run-a': () => run,
  })
  expect(mount.textContent).toContain('Active evaluation')
  expect(mount.querySelector('[role="alert"]')).toBeNull()
  requests.length = 0
  await tick()
  expect(requests).toEqual(['/jobs/active'])
  live = false
  await tick()
  expect(requests).toEqual(['/jobs/active', '/jobs/active', '/jobs/job-a', '/runs/run-a'])
  expect(mount.textContent).toContain('Trial results')
  expect(mount.textContent).not.toContain('已排队')
  requests.length = 0
  await tick(9000)
  expect(requests).toEqual([])
})

async function click(label: string) {
  const button = Array.from(mount.querySelectorAll('button')).find(item => item.textContent.trim() === label)
  if (!button) throw new Error('Missing button ' + label)
  await act(async () => button.click())
}

it('loads older jobs and runs independently on demand with opaque cursors', async () => {
  const complete = { ...active, status: 'completed' }
  const requests = await renderApp({
    '/jobs': () => ({ items: [complete], next_cursor: 'jobs+/=' }),
    '/runs': () => ({ items: [run], next_cursor: 'runs+/=' }),
    '/jobs?cursor=jobs%2B%2F%3D': () => ({
      items: [{ ...complete, job_id: 'job-b', experiment: { experiment_id: 'Older job' } }], next_cursor: null,
    }),
    '/runs?cursor=runs%2B%2F%3D': () => ({
      items: [{ ...run, run_id: 'run-b', display_name: 'Older results' }], next_cursor: null,
    }),
  })
  expect(mount.textContent).toContain('1+ 个运行')
  expect(mount.textContent).not.toContain('Older')
  requests.length = 0
  await click('加载更多任务')
  expect(mount.textContent).toContain('Older job')
  expect(mount.textContent).not.toContain('Older results')
  await click('加载更多运行')
  expect(mount.textContent).toContain('Trial results')
  expect(mount.textContent).toContain('Older results')
  expect(mount.textContent).not.toContain('加载更多')
  expect(requests).toEqual(['/jobs?cursor=jobs%2B%2F%3D', '/runs?cursor=runs%2B%2F%3D'])
})

it('opens a case deep link outside the first page without replacing it with a recent run', async () => {
  const requests = await renderApp({
    '/runs': () => ({ items: [run], next_cursor: 'more' }),
    '/runs/older': () => ({ ...run, run_id: 'older' }),
    '/runs/older/cases/index': () => ({ run_id: 'older', cases: [] }),
  }, '#/cases?run=older')
  expect(requests).toContain('/runs/older')
  expect(requests).toContain('/runs/older/cases/index')
  expect(requests).not.toContain('/runs/run-a/cases/index')
  expect(location.hash).toBe('#/cases?run=older')
  expect(mount.querySelector('[role="alert"]')).toBeNull()
})

it('allows retry after a failed direct read without showing an unrelated run', async () => {
  let unavailable = true
  const requests = await renderApp({
    '/runs': () => ({ items: [run], next_cursor: 'more' }),
    '/runs/older': () => unavailable ? Response.json({ detail: 'temporarily unavailable' }, { status: 503 })
      : { ...run, run_id: 'older', state: 'failed', display_name: 'Linked result' },
    '/runs/older/summary': () => ({ run_id: 'older', availability: 'unavailable' }),
  }, '#/runs?run=older')
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('temporarily unavailable')
  expect(mount.textContent).not.toContain('Trial results')
  unavailable = false
  await act(async () => mount.querySelector<HTMLButtonElement>('button[aria-label="刷新数据"]')?.click())
  expect(mount.textContent).toContain('Linked result')
  expect(requests).not.toContain('/runs/run-a/summary')
  expect(requests).not.toContain('/runs?cursor=more')
})

it('shows newly assigned run IDs and reconciles terminal jobs independently of a delayed run read', async () => {
  let stage = 'queued'
  let finish!: (value: typeof run) => void
  const delayed = new Promise<typeof run>(resolve => { finish = resolve })
  const requests = await renderApp({
    '/jobs/active': () => stage === 'queued' ? [active] : stage === 'running'
      ? [{ ...active, status: 'running', run_id: run.run_id, updated_at: '2026-12-01T10:01:00Z' }] : [],
    '/jobs/job-a': () => ({ ...active, status: 'completed', run_id: run.run_id, updated_at: '2026-12-01T10:02:00Z' }),
    '/runs/run-a': () => stage === 'running' ? { ...run, display_name: 'Live result', state: 'running' } : delayed,
  })
  stage = 'running'
  await tick()
  expect(mount.textContent).toContain('Live result')
  requests.length = 0
  await tick()
  expect(requests).toEqual(['/jobs/active'])
  stage = 'completed'
  await tick()
  expect(mount.textContent).toContain('0 个活动评测')
  await act(async () => finish(run))
  expect(mount.textContent).toContain('Trial results')
  expect(mount.textContent).not.toContain('Live result')
})

it('retries only a failed run read after its job leaves the active list', async () => {
  let live = true
  let available = false
  const requests = await renderApp({
    '/jobs/active': () => live ? [active] : [],
    '/jobs/job-a': () => ({ ...active, status: 'completed', run_id: 'run-a', updated_at: '2026-12-01T10:02:00Z' }),
    '/runs/run-a': () => available ? run : Response.json({ detail: 'busy' }, { status: 503 }),
  })
  live = false
  await tick()
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('busy')
  expect(mount.textContent).toContain('0 个活动评测')
  requests.length = 0
  available = true
  await tick()
  expect(requests).toEqual(['/runs/run-a'])
  expect(mount.textContent).toContain('Trial results')
  expect(mount.querySelector('[role="alert"]')).toBeNull()
})

it('keeps other terminal updates when one job lookup fails', async () => {
  const other = { ...active, job_id: 'job-b', experiment: { experiment_id: 'Other trial' } }
  let live = true
  let retry = false
  const requests = await renderApp({
    '/jobs/active': () => live ? [active, other] : [],
    '/jobs/job-a': () => ({ ...active, status: 'completed', run_id: 'run-a', updated_at: '2026-12-01T10:02:00Z' }),
    '/jobs/job-b': () => retry ? { ...other, status: 'cancelled' } : Response.json({ detail: 'busy' }, { status: 503 }),
    '/runs/run-a': () => run,
  })
  live = false
  await tick()
  expect(mount.textContent).toContain('Trial results')
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('busy')
  retry = true
  requests.length = 0
  await tick()
  expect(requests).toEqual(['/jobs/active', '/jobs/job-b'])
  expect(mount.textContent).toContain('已取消')
  expect(mount.querySelector('[role="alert"]')).toBeNull()
})

it('updates cancelled jobs directly and never revives one from a pending active response', async () => {
  let inFlight = false
  let finish!: (value: (typeof active)[]) => void
  const pending = new Promise<(typeof active)[]>(resolve => { finish = resolve })
  const requests = await renderApp({
    '/jobs/active': () => inFlight ? pending : [active],
    '/jobs/job-a/cancel': init => init?.method === 'POST' ? { ...active, status: 'cancelled' } : Response.error(),
  })
  inFlight = true
  await tick()
  requests.length = 0
  await click('取消')
  expect(mount.textContent).toContain('已取消')
  expect(mount.textContent).toContain('0 个活动评测')
  await act(async () => finish([active]))
  await tick()
  expect(mount.textContent).toContain('已取消')
  expect(requests).toEqual(['/jobs/job-a/cancel'])
})
