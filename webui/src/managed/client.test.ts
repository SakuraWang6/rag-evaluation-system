import { afterEach, describe, expect, it, vi } from 'vitest'
import contract from '../../../contracts/webui-critical-api.json'
import { api, streamPath } from './client'
import type { Coordinate, Disclosure } from './types'

const id = '10000000-0000-4000-8000-000000000024'
const run = 'a'.repeat(32)
const grant: Disclosure = {
  disclosure_id: id, report_digest: 'sha256:' + 'a'.repeat(64),
  expires_at: '2099-01-01T00:00:00Z', scope: 'DISCLOSED',
}
const row: Coordinate = { run_id: run, case_id: 'F03-Q02', domain: 'finance', arm_code: 'A', repetition: 1 }
const payload = {
  ...row, study_id: id, visibility: 'DISCLOSED', registration_id: id, report_digest: grant.report_digest,
  preview_digest: grant.report_digest, registration_digest: grant.report_digest,
}
const bodies: Record<string, unknown[]> = {
  session: [], jobs: [id], studies: [], run: [run], study: [id], disclosures: [id], report: [id, grant],
  preview: [{ study_id: id, owned: true }],
  inspect: [id, grant, row], history: [], registration: [id], audit: [id, 0], versions: [id],
  approve: [{}], reject: [id, {}], freeze: [{}], disclose: [{}], revoke: [id, {}],
}

afterEach(() => vi.unstubAllGlobals())

describe.each(contract.managed_operations)('trusted API · $id', operation => {
  it('matches route, method, scope, cache and credential boundaries', async () => {
    const expected = operation.server_path.replace('{id}', id).replace('{runId}', run)
      .replace('{run}', run).replace('{caseId}', row.case_id)
    let route: string
    if (operation.response_type === 'text/event-stream') {
      const kind = operation.id === 'runEvents' ? 'run' : 'study'
      route = streamPath({ kind, id: kind === 'run' ? run : id }, 'ev1_test')
    } else {
      const fetcher = vi.fn(async (_url: string, _init: RequestInit) =>
        Response.json(payload, { status: Number(operation.success_status) }))
      vi.stubGlobal('fetch', fetcher)
      const send = api[operation.id as keyof typeof api] as (...args: unknown[]) => Promise<unknown>
      await send(...bodies[operation.id])
      const [url, init] = fetcher.mock.calls[0]
      expect(init).toMatchObject({
        cache: 'no-store', credentials: 'same-origin', redirect: 'error', mode: 'same-origin',
        method: operation.method, referrerPolicy: 'no-referrer',
      })
      const headers = new Headers(init.headers)
      expect(headers.has('Idempotency-Key')).toBe(operation.method === 'POST')
      if (operation.id === 'revoke') expect(headers.get('If-Match')).toBe('"disclosure-v1"')
      for (const key of ['Authorization', 'X-Proxy-Secret', 'X-Role', 'X-Principal-Id']) expect(headers.has(key)).toBe(false)
      route = url
    }
    const url = new URL(route, 'https://test.invalid')
    expect(route.startsWith('/api/v1/')).toBe(true)
    expect(url.pathname).toBe(expected)
    expect([...url.searchParams.keys()]).toEqual(operation.query ?? [])
    if (operation.id === 'inspect' || operation.id === 'report') {
      expect(url.searchParams.get('disclosure_id')).toBe(grant.disclosure_id)
      expect(url.searchParams.get('report_digest')).toBe(grant.report_digest)
    }
  })
})

it('rejects a stale case, wrong report digest, or different visibility even after HTTP success', async () => {
  const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ ...payload, repetition: 2 }))
    .mockResolvedValueOnce(Response.json({ ...payload, report_digest: 'other' }))
    .mockResolvedValueOnce(Response.json({ ...payload, visibility: 'SEALED_PROGRESS_ONLY' }))
  vi.stubGlobal('fetch', fetcher)
  await expect(api.inspect(id, grant, row)).rejects.toMatchObject({ status: 403 })
  await expect(api.report(id, grant)).rejects.toMatchObject({ status: 403 })
  await expect(api.report(id, grant)).rejects.toMatchObject({ status: 403 })
  await expect(api.report(id, { ...grant, expires_at: '2000-01-01' })).rejects.toMatchObject({ status: 403 })
  expect(fetcher).toHaveBeenCalledTimes(3)
})

it('does not request previews for shared studies and rejects mismatched or unpinned responses', async () => {
  const owned = { study_id: id, owned: true }
  const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ ...payload, study_id: 'other' }))
    .mockResolvedValueOnce(Response.json({ ...payload, preview_digest: 'not-a-pin' }))
    .mockResolvedValueOnce(Response.json({ ...payload, registration_id: 'other' }))
    .mockResolvedValueOnce(Response.json({ ...payload, registration_digest: 'not-a-pin' }))
  vi.stubGlobal('fetch', fetcher)
  await expect(api.preview({ ...owned, owned: false })).rejects.toMatchObject({ status: 403 })
  expect(fetcher).not.toHaveBeenCalled()
  for (const request of [() => api.preview(owned), () => api.registration(id)]) {
    for (let attempt = 0; attempt < 2; attempt++) await expect(request()).rejects.toMatchObject({ status: 403 })
  }
})
