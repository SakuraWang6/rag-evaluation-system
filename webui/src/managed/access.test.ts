import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import fixtures from '../../../contracts/managed-progress-v1.json'
import { retainedGrant, verifySession, watchAccess } from './access'
import { api, RequestError } from './client'
import { watchProgress } from './progress'
import type { Disclosure, Page, Session, Snapshot } from './types'

const owner: Session = { role: 'researcher', subject_id: 'owner' }
const study = fixtures.disclosedSnapshot.study_id
const grant: Disclosure = {
  scope: 'DISCLOSED', disclosure_id: 'grant', report_digest: 'sha256:' + 'b'.repeat(64),
  expires_at: '2099-01-01T00:00:00Z',
}

function setup() {
  const session = vi.spyOn(api, 'session').mockResolvedValue(owner)
  const read = vi.spyOn(api, 'disclosures').mockResolvedValue({ items: [grant] })
  const update = vi.fn<(grants: Disclosure[]) => void>()
  const lost = vi.fn()
  return { session, read, update, lost, start: () => watchAccess(study, owner, update, lost) }
}

function pending<T>() {
  let finish!: (value: T) => void
  const result = new Promise<T>(resolve => { finish = resolve })
  return { result, finish }
}

beforeEach(() => { vi.useFakeTimers() })
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('disclosure checks on a mounted study', () => {
  it('hides on HTTP 503 and rechecks the same user after completion, without SSE or a remount', async () => {
    let sessions = 0
    let reads = 0
    vi.stubGlobal('fetch', async (url: string) => {
      if (url.endsWith('/session')) {
        sessions++
        return Response.json(owner)
      }
      expect(url).toBe('/api/v1/disclosures?study_id=' + study)
      return ++reads === 2 ? Response.json({ code: 'POLICY_STORE_UNAVAILABLE' }, { status: 503 })
        : Response.json({ items: [grant] })
    })
    const stream = vi.fn()
    vi.stubGlobal('EventSource', stream)
    const status = vi.spyOn(api, 'study').mockResolvedValue(fixtures.disclosedSnapshot as Snapshot)
    const progress = vi.fn()
    const endProgress = watchProgress({ kind: 'study', id: study }, progress)
    let selected: Disclosure | undefined
    const update = vi.fn((list: Disclosure[]) => { selected = retainedGrant(selected, list) })
    const stop = watchAccess(study, owner, update)
    await vi.advanceTimersByTimeAsync(0)
    selected = grant
    await vi.advanceTimersByTimeAsync(4000)
    expect(progress.mock.lastCall?.[0].phase).toBe('terminal')
    expect(stream).not.toHaveBeenCalled()
    expect(reads).toBe(2)
    expect(selected).toBeUndefined()
    expect(update.mock.calls).toEqual([[[grant]], [[]]])
    await vi.advanceTimersByTimeAsync(8500)
    expect(status).toHaveBeenCalledTimes(2)
    expect(reads).toBe(4)
    expect(sessions).toBe(7) // Four preflight checks and three successful lists verified before display.
    expect(selected).toBeUndefined()
    expect(update.mock.calls).toEqual([[[grant]], [[]], [[grant]], [[grant]]])
    stop()
    endProgress()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('keeps only the explicitly selected, unchanged and unexpired version', () => {
    expect(retainedGrant(grant, [{ ...grant }])).toBe(grant)
    expect(retainedGrant(undefined, [grant])).toBeUndefined()
    for (const patch of [{ disclosure_id: 'other' }, { report_digest: 'sha256:' + 'c'.repeat(64) },
      { expires_at: '2098-01-01T00:00:00Z' }]) {
      expect(retainedGrant(grant, [{ ...grant, ...patch }])).toBeUndefined()
    }
    const expired = { ...grant, expires_at: new Date(Date.now()).toISOString() }
    expect(retainedGrant(expired, [expired])).toBeUndefined()
  })

  it('binds a retry to the original recipient even if both surrounding sessions would see that user', async () => {
    const conditions: (string | null)[] = []
    const foreign = { ...grant, disclosure_id: 'other-account' }
    let sessions = 0
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      if (url.endsWith('/session')) {
        sessions++
        return Response.json(owner)
      }
      const condition = new Headers(init.headers).get('If-Disclosure-Recipient')
      conditions.push(condition)
      if (conditions.length === 1) return Response.json({ items: [grant] })
      if (conditions.length === 2) return Response.json({}, { status: 503 })
      // Only the list request was handled as another account.
      return condition === owner.subject_id ? Response.json({ code: 'PRECONDITION_FAILED' }, { status: 412 })
        : Response.json({ items: [foreign] })
    })
    const update = vi.fn()
    const lost = vi.fn()
    const stop = watchAccess(study, owner, update, lost)
    await vi.advanceTimersByTimeAsync(60000)
    expect(conditions).toEqual(['owner', 'owner', 'owner'])
    expect(sessions).toBe(4)
    expect(update.mock.calls).toEqual([[[grant]], [[]], [[]]])
    expect(lost).toHaveBeenCalledOnce()
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('backs off consecutive network errors, caps the delay and resets it after success', async () => {
    const { session, read, update, start } = setup()
    read.mockRejectedValue(new TypeError('offline'))
    const stop = start()
    await vi.advanceTimersByTimeAsync(0)
    let calls = 1
    for (const ms of [4000, 8000, 16000, 32000, 32000]) {
      expect(update).toHaveBeenLastCalledWith([])
      await vi.advanceTimersByTimeAsync(ms - 1)
      expect(read).toHaveBeenCalledTimes(calls)
      await vi.advanceTimersByTimeAsync(1)
      expect(session).toHaveBeenCalledTimes(++calls)
      expect(update).toHaveBeenCalledTimes(calls)
    }
    read.mockResolvedValue({ items: [grant] })
    await vi.advanceTimersByTimeAsync(32000)
    expect(update).toHaveBeenLastCalledWith([grant])
    read.mockRejectedValueOnce(new RequestError(503))
    await vi.advanceTimersByTimeAsync(4000)
    expect(update).toHaveBeenLastCalledWith([])
    await vi.advanceTimersByTimeAsync(4000)
    expect(update).toHaveBeenLastCalledWith([grant])
    expect(read).toHaveBeenCalledTimes(calls + 3)
    stop()
    expect(vi.getTimerCount()).toBe(0)
  })

  it.each(['session', 'disclosures', 'confirmation'])('drops a stalled %s, then ignores its late success after a fresh empty list', async endpoint => {
    const { session, read, update, start } = setup()
    const stop = start()
    await vi.advanceTimersByTimeAsync(0)
    const me = pending<Session>()
    const slow = pending<Page<Disclosure>>()
    if (endpoint === 'session') session.mockReturnValueOnce(me.result)
    else if (endpoint === 'disclosures') read.mockReturnValueOnce(slow.result)
    else {
      session.mockResolvedValueOnce(owner).mockReturnValueOnce(me.result)
      read.mockResolvedValueOnce({ items: [grant] })
    }
    read.mockResolvedValue({ items: [] })
    await vi.advanceTimersByTimeAsync(7999)
    expect(update.mock.calls).toEqual([[[grant]]])
    await vi.advanceTimersByTimeAsync(1)
    expect(session.mock.lastCall?.[0]?.aborted).toBe(true)
    expect(update.mock.calls).toEqual([[[grant]], [[]]])
    await vi.advanceTimersByTimeAsync(4000)
    expect(update.mock.calls).toEqual([[[grant]], [[]], [[]]])
    me.finish(owner)
    slow.finish({ items: [grant] })
    await vi.advanceTimersByTimeAsync(60000)
    expect(session).toHaveBeenCalledTimes(endpoint === 'confirmation' ? 5 : 4)
    expect(read).toHaveBeenCalledTimes(endpoint === 'session' ? 2 : 3)
    expect(update).toHaveBeenCalledTimes(3)
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('recovers from a session outage only after the same subject is verified again', async () => {
    const { session, read, update, start } = setup()
    const stop = start()
    await vi.advanceTimersByTimeAsync(0)
    session.mockRejectedValueOnce(new RequestError(503))
    await vi.advanceTimersByTimeAsync(4000)
    expect(read).toHaveBeenCalledOnce()
    expect(update).toHaveBeenLastCalledWith([])
    await vi.advanceTimersByTimeAsync(4000)
    expect(session).toHaveBeenCalledTimes(5)
    expect(read).toHaveBeenCalledTimes(2)
    expect(update).toHaveBeenLastCalledWith([grant])
    stop()
  })

  it.each([{ ...owner, subject_id: 'other' }, { ...owner, role: 'approver' } as const])(
    'stops before reading another subject or role, including during a retry', async other => {
      const { session, read, update, lost, start } = setup()
      const stop = start()
      await vi.advanceTimersByTimeAsync(0)
      read.mockRejectedValueOnce(new TypeError('offline'))
      await vi.advanceTimersByTimeAsync(4000)
      session.mockResolvedValueOnce(other)
      await vi.advanceTimersByTimeAsync(60000)
      expect(update.mock.calls).toEqual([[[grant]], [[]], [[]]])
      expect(lost).toHaveBeenCalledOnce()
      expect(session).toHaveBeenCalledTimes(4)
      expect(read).toHaveBeenCalledTimes(2)
      expect(vi.getTimerCount()).toBe(0)
      stop()
    })

  it.each([200, 401, 403, 404])('stops on confirmed loss of access (HTTP %i)', async status => {
    const { session, read, update, lost, start } = setup()
    const stop = start()
    await vi.advanceTimersByTimeAsync(0)
    if (status === 200) read.mockResolvedValueOnce({ items: [] })
    else read.mockRejectedValueOnce(new RequestError(status))
    await vi.advanceTimersByTimeAsync(60000)
    expect(session).toHaveBeenCalledTimes(3)
    expect(read).toHaveBeenCalledTimes(2)
    expect(lost).toHaveBeenCalledTimes(status === 401 ? 1 : 0)
    expect(update.mock.calls).toEqual([[[grant]], [[]]])
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it.each([401, 403, 404, 503])('discards a pending list on report or case HTTP %i', async status => {
    const { session, read, update, lost, start } = setup()
    const slow = pending<Page<Disclosure>>()
    read.mockResolvedValueOnce({ items: [grant] }).mockReturnValueOnce(slow.result)
    const stop = start()
    await vi.advanceTimersByTimeAsync(4000)
    stop.denied(new RequestError(status), grant)
    expect(read.mock.calls[1][1]?.aborted).toBe(true)
    expect(lost).toHaveBeenCalledTimes(status === 401 ? 1 : 0)
    slow.finish({ items: [grant] })
    await vi.advanceTimersByTimeAsync(3999)
    expect(update.mock.calls).toEqual([[[grant]], [[]]])
    expect(read).toHaveBeenCalledTimes(2)
    expect(session).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(1)
    expect(read).toHaveBeenCalledTimes(status === 503 ? 3 : 2)
    expect(update).toHaveBeenLastCalledWith(status === 503 ? [grant] : [])
    if (status !== 503) expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it.each([403, 404])('rechecks independent grants for the same digest after one receives HTTP %i', async status => {
    const { session, read, update, lost, start } = setup()
    const other = { ...grant, disclosure_id: 'independent' }
    const stale = pending<Page<Disclosure>>()
    read.mockResolvedValue({ items: [grant, other] })
      .mockResolvedValueOnce({ items: [grant, other] }).mockReturnValueOnce(stale.result)
    const stop = start()
    await vi.advanceTimersByTimeAsync(4000)
    stop.denied(new RequestError(status), grant)
    expect(read.mock.calls[1][1]?.aborted).toBe(true)
    await vi.advanceTimersByTimeAsync(3999)
    expect(read).toHaveBeenCalledTimes(2)
    expect(update.mock.calls).toEqual([[[grant, other]], [[]]])
    const confirmation = pending<Session>()
    session.mockResolvedValueOnce(owner).mockReturnValueOnce(confirmation.result)
    await vi.advanceTimersByTimeAsync(1)
    expect(read).toHaveBeenCalledTimes(3)
    expect(read.mock.lastCall?.[2]).toBe(owner.subject_id)
    expect(update).toHaveBeenLastCalledWith([])
    confirmation.finish(owner)
    await vi.advanceTimersByTimeAsync(0)
    expect(update).toHaveBeenLastCalledWith([other])
    stale.finish({ items: [grant] })
    await vi.advanceTimersByTimeAsync(4000)
    expect(update.mock.calls).toEqual([[[grant, other]], [[]], [[other]], [[other]]])
    expect(session).toHaveBeenCalledTimes(7)
    expect(read).toHaveBeenCalledTimes(4)
    expect(lost).not.toHaveBeenCalled()
    stop.denied(new RequestError(status), other)
    expect(update).toHaveBeenLastCalledWith([])
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it.each(['empty', 'rejected only', 'forbidden list', 'new account'])(
    'stops rechecking other versions on %s', async outcome => {
      const { session, read, update, lost, start } = setup()
      const other = { ...grant, disclosure_id: 'independent' }
      read.mockResolvedValueOnce({ items: [grant, other] })
      const stop = start()
      await vi.advanceTimersByTimeAsync(0)
      stop.denied(new RequestError(403), grant)
      if (outcome === 'empty') read.mockResolvedValueOnce({ items: [] })
      if (outcome === 'forbidden list') read.mockRejectedValueOnce(new RequestError(403))
      if (outcome === 'new account') session.mockResolvedValueOnce({ ...owner, subject_id: 'other' })
      await vi.advanceTimersByTimeAsync(60000)
      expect(read).toHaveBeenCalledTimes(outcome === 'new account' ? 1 : 2)
      expect(lost).toHaveBeenCalledTimes(outcome === 'new account' ? 1 : 0)
      expect(update.mock.calls).toEqual([[[grant, other]], [[]], [[]]])
      expect(vi.getTimerCount()).toBe(0)
      stop()
    })

  it.each(['subject', 'role', 'denial'])('invalidates the whole workspace on a mid-retry %s change', async reason => {
    const { session, read, update, lost, start } = setup()
    const slow = pending<Page<Disclosure>>()
    const stop = start()
    await vi.advanceTimersByTimeAsync(0)
    read.mockRejectedValueOnce(new RequestError(503)).mockReturnValueOnce(slow.result)
    await vi.advanceTimersByTimeAsync(8000)
    expect(read).toHaveBeenCalledTimes(3)
    if (reason === 'denial') session.mockRejectedValueOnce(new RequestError(403))
    else session.mockResolvedValueOnce(reason === 'role' ? { ...owner, role: 'approver' } : { ...owner, subject_id: 'other' })
    slow.finish({ items: [{ ...grant, disclosure_id: 'other' }] })
    await vi.advanceTimersByTimeAsync(60000)
    expect(lost).toHaveBeenCalledOnce()
    expect(update.mock.calls).toEqual([[[grant]], [[]], [[]]])
    expect(session).toHaveBeenCalledTimes(5)
    expect(read).toHaveBeenCalledTimes(3)
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('applies a removal immediately and withholds additions until identity is confirmed', async () => {
    const { session, read, update, start } = setup()
    const check = pending<Session>()
    const other = { ...grant, disclosure_id: 'other' }
    const stop = start()
    await vi.advanceTimersByTimeAsync(0)
    session.mockResolvedValueOnce(owner).mockReturnValueOnce(check.result)
    read.mockResolvedValueOnce({ items: [other] })
    await vi.advanceTimersByTimeAsync(4000)
    expect(update.mock.calls).toEqual([[[grant]], [[]]])
    check.finish(owner)
    await vi.advanceTimersByTimeAsync(0)
    expect(update.mock.calls).toEqual([[[grant]], [[]], [[other]]])
    stop()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('does not extend a newly received grant past its expiry during confirmation', async () => {
    const { session, read, update, start } = setup()
    const check = pending<Session>()
    const expiring = { ...grant, expires_at: new Date(Date.now() + 1000).toISOString() }
    read.mockResolvedValueOnce({ items: [expiring] })
    session.mockResolvedValueOnce(owner).mockReturnValueOnce(check.result)
    const stop = start()
    await vi.advanceTimersByTimeAsync(1000)
    expect(update).not.toHaveBeenCalled()
    check.finish(owner)
    await vi.advanceTimersByTimeAsync(60000)
    expect(update.mock.calls).toEqual([[[]]])
    expect(read).toHaveBeenCalledOnce()
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('backs off failed confirmations without granting access or duplicating polls', async () => {
    const { session, read, update, lost, start } = setup()
    for (let i = 0; i < 3; i++) {
      session.mockResolvedValueOnce(owner).mockRejectedValueOnce(new RequestError(503))
    }
    const stop = start()
    await vi.advanceTimersByTimeAsync(27999)
    expect(session).toHaveBeenCalledTimes(6)
    expect(read).toHaveBeenCalledTimes(3)
    expect(update.mock.calls).toEqual([[[]], [[]], [[]]])
    expect(lost).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(session).toHaveBeenCalledTimes(8)
    expect(read).toHaveBeenCalledTimes(4)
    expect(update).toHaveBeenLastCalledWith([grant])
    stop()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('rejects a changed session and ignores checks from a cleared report', async () => {
    const { session } = setup()
    const controller = new AbortController()
    session.mockResolvedValueOnce({ ...owner, subject_id: 'other' })
    await expect(verifySession(owner, controller.signal)).rejects.toMatchObject({ status: 401 })
    const check = pending<Session>()
    session.mockReturnValueOnce(check.result)
    const pendingCheck = verifySession(owner, controller.signal)
    controller.abort()
    check.finish(owner)
    await expect(pendingCheck).rejects.toMatchObject({ name: 'AbortError' })
    await expect(verifySession(owner, controller.signal)).rejects.toMatchObject({ name: 'AbortError' })
    expect(session).toHaveBeenCalledTimes(2)
  })

  it.each(['expiry', 'unmount'])('invalidates an in-flight disclosure on %s, even when abort is ignored', async reason => {
    const { read, update, start } = setup()
    const expiring = { ...grant, expires_at: new Date(Date.now() + 4500).toISOString() }
    const slow = pending<Page<Disclosure>>()
    read.mockResolvedValueOnce({ items: [expiring] }).mockReturnValueOnce(slow.result)
    const stop = start()
    await vi.advanceTimersByTimeAsync(4000)
    if (reason === 'unmount') stop()
    await vi.advanceTimersByTimeAsync(500)
    expect(read.mock.calls[1][1]?.aborted).toBe(true)
    slow.finish({ items: [grant] })
    await vi.advanceTimersByTimeAsync(60000)
    expect(read).toHaveBeenCalledTimes(2)
    expect(update.mock.calls).toEqual(reason === 'expiry' ? [[[expiring]], [[]]] : [[[expiring]]])
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })
})
