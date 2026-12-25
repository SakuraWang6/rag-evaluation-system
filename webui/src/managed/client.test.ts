import { afterEach, describe, expect, it, vi } from 'vitest'
import contract from '../../../contracts/webui-critical-api.json'
import { api, reportError, streamPath } from './client'
import type { Coordinate, Disclosure } from './types'

const id = '10000000-0000-4000-8000-000000000024'
const run = 'a'.repeat(32)
const grant: Disclosure = {
  disclosure_id: id, report_digest: 'sha256:' + 'a'.repeat(64),
  expires_at: '2099-01-01T00:00:00Z', scope: 'DISCLOSED',
}
const row: Coordinate = { run_id: run, case_id: 'F03-Q02', domain: 'finance', arm_code: 'A', repetition: 1 }
const recipient = "team +!()'*/%,:@~"
const encodedRecipient = 'team%20%2B%21%28%29%27%2A%2F%25%2C%3A%40~'
const payload = {
  ...row, study_id: id, visibility: 'DISCLOSED', registration_id: id, report_digest: grant.report_digest,
  preview_digest: grant.report_digest, registration_digest: grant.report_digest,
}
const bodies: Record<string, unknown[]> = {
  session: [], jobs: [id], studies: [], run: [run], study: [id],
  disclosures: [id, undefined, recipient], report: [id, grant],
  preview: [{ study_id: id, owned: true }],
  inspect: [id, grant, row], history: [], registration: [id], audit: [id, 0], versions: [id],
  approve: [{}], reject: [id, {}], freeze: [{}], disclose: [{}], revoke: [id, {}],
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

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
      const timeout = vi.spyOn(AbortSignal, 'timeout')
      const send = api[operation.id as keyof typeof api] as (...args: unknown[]) => Promise<unknown>
      await send(...bodies[operation.id])
      const batch = ['approve', 'freeze', 'report', 'inspect'].includes(operation.id)
      expect(timeout).toHaveBeenCalledWith(batch ? 125 * 60_000 : operation.method === 'POST' ? 90_000 : 12_000)
      const [url, init] = fetcher.mock.calls[0]
      expect(init).toMatchObject({
        cache: 'no-store', credentials: 'same-origin', redirect: 'error', mode: 'same-origin',
        method: operation.method, referrerPolicy: 'no-referrer',
      })
      const headers = new Headers(init.headers)
      expect(headers.has('Idempotency-Key')).toBe(operation.method === 'POST')
      expect(operation.recipient_header).toBe(operation.id === 'disclosures' ? 'If-Disclosure-Recipient' : undefined)
      expect(headers.get('If-Disclosure-Recipient')).toBe(operation.recipient_header ? encodedRecipient : null)
      expect(url).not.toContain(encodedRecipient)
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

it('pins disclosure recipients in UTF-8 and never sends an unbound list for an empty subject', async () => {
  const fetcher = vi.fn(async (_url: string, _init: RequestInit) => Response.json({ items: [] }))
  vi.stubGlobal('fetch', fetcher)
  expect(() => api.disclosures(id, undefined, '')).toThrow()
  expect(fetcher).not.toHaveBeenCalled()
  await api.disclosures(id, undefined, '李/%2F')
  const [url, init] = fetcher.mock.calls[0]
  expect(url).toBe('/api/v1/disclosures?study_id=' + id)
  expect(new Headers(init.headers).get('If-Disclosure-Recipient')).toBe('%E6%9D%8E%2F%252F')
})

describe('long batch requests', () => {
  const operations = {
    approve: (signal: AbortSignal) => api.approve({}, signal),
    freeze: (signal: AbortSignal) => api.freeze({}, signal),
    report: (signal: AbortSignal) => api.report(id, grant, signal),
    inspect: (signal: AbortSignal) => api.inspect(id, grant, row, signal),
  }
  const pending = () => {
    const fetcher = vi.fn((_url: string, options: RequestInit) => new Promise<Response>((_, reject) => {
      const signal = options.signal!
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }))
    vi.stubGlobal('fetch', fetcher)
    return fetcher
  }
  it.each(Object.entries(operations))('aborts %s immediately when the owning view is cleared', async (_, send) => {
    const fetcher = pending()
    const controller = new AbortController()
    const request = send(controller.signal)
    controller.abort()
    await expect(request).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(fetcher.mock.calls[0][1].signal?.aborted).toBe(true)
  })

  it('reports an expired client deadline without replaying a freeze', async () => {
    const fetcher = pending()
    const deadline = new AbortController()
    vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal)
    const request = api.freeze({})
    deadline.abort(new DOMException('expired', 'TimeoutError'))
    await expect(request).rejects.toMatchObject({ status: 504, code: 'REPORT_TIMEOUT' })
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('times out a single approval without replaying it or reporting a freeze failure', async () => {
    const fetcher = pending()
    const deadline = new AbortController()
    vi.spyOn(AbortSignal, 'timeout').mockReturnValue(deadline.signal)
    const request = api.approve({ registration_id: id })
    deadline.abort(new DOMException('expired', 'TimeoutError'))
    await expect(request).rejects.toMatchObject({ status: 504, code: undefined })
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(fetcher.mock.calls[0][0]).toBe('/api/v1/grants')
  })

  it.each([
    [422, 'REPORT_CAPACITY_EXCEEDED'], [422, 'INVALID_REPORT_IDENTIFIER'],
    [502, 'ENGINE_RESPONSE_TOO_LARGE'], [504, 'REPORT_TIMEOUT'],
  ] as const)('allows only the expected message for %i %s', async (status, code) => {
    const privateData = { message: 'secret path', details: 'private text' }
    const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ code, ...privateData }, { status }))
      .mockResolvedValueOnce(Response.json({ code, ...privateData }, { status: 403 }))
      .mockResolvedValueOnce(Response.json({ code: 'secret path' }, { status }))
      .mockResolvedValueOnce(new Response('private text', { status }))
    vi.stubGlobal('fetch', fetcher)
    const error = await api.report(id, grant).catch((reason: unknown) => reason)
    expect(reportError(error)).toBe(code)
    expect(JSON.stringify(error)).not.toMatch(/secret path|private text/)
    for (const expected of [403, status, status]) {
      const hidden = await api.report(id, grant).catch((reason: unknown) => reason)
      expect(hidden).toMatchObject({ status: expected })
      expect(reportError(hidden)).toBeUndefined()
    }
  })

  it('rechecks disclosure expiry after the response arrives', async () => {
    const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2098-12-31T23:59:59Z'))
    vi.stubGlobal('fetch', async () => {
      clock.mockReturnValue(Date.parse(grant.expires_at))
      return Response.json(payload)
    })
    await expect(api.report(id, grant)).rejects.toMatchObject({ status: 403 })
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
