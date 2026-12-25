// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { localeStorageKey } from '../i18n'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { Workspace } from './Workspace'

let mount: HTMLDivElement
let root: Root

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

async function click(label: string) {
  const button = Array.from(mount.querySelectorAll('button')).find(item => item.textContent.trim() === label)
  if (!button) throw new Error('Missing button ' + label)
  await act(async () => button.click())
}

it('requests and refreshes only the selected development job page, including after going back', async () => {
  const cursors: (string | null)[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const url = new URL(String(input), location.origin)
    if (url.pathname === '/api/v1/session') return Response.json({ role: 'researcher', subject_id: 'synthetic' })
    if (url.pathname === '/api/v1/studies') return Response.json({ items: [] })
    if (url.pathname === '/api/v1/jobs') {
      const cursor = url.searchParams.get('cursor')
      cursors.push(cursor)
      const id = cursor === 'page+two/' ? 'two' : 'one'
      return Response.json({
        items: [{ job_id: 'job-' + id, run_id: 'run-' + id, status: 'COMPLETED', completed: 1, total: 1 }],
        next_cursor: cursor ? null : 'page+two/',
      })
    }
    if (url.pathname.endsWith('/progress')) return Response.json({
      schema_version: 1, visibility: 'DEV', status: 'COMPLETED', cursor: 'ev1_test',
      completed: 1, total: 1, run_id: url.pathname.split('/')[4],
    })
    throw new Error('Unexpected request ' + url.pathname)
  })
  await act(async () => root.render(<LocaleProvider><Workspace /></LocaleProvider>))
  expect(cursors).toEqual([null])
  expect(mount.querySelector('progress')?.value).toBe(1)
  expect(mount.textContent).toContain('run-one')
  await click('下一页')
  expect(mount.textContent).toContain('run-two')
  expect(mount.textContent).not.toContain('run-one')
  await act(async () => { await vi.advanceTimersByTimeAsync(10000) })
  expect(cursors).toEqual([null, 'page+two/', 'page+two/'])
  await click('上一页')
  expect(cursors.at(-1)).toBeNull()
  expect(mount.textContent).toContain('run-one')
})
