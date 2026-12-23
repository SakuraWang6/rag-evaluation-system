import { afterEach, describe, expect, it, vi } from 'vitest'
import fixtures from '../../../contracts/managed-progress-v1.json'
import { watchAccess } from './access'
import { api, RequestError } from './client'
import { snapshot, watchProgress, type Progress } from './progress'
import type { Disclosure, Session, Snapshot, Target } from './types'

class Stream extends EventTarget {
  static current: Stream
  onopen?: () => void
  onerror?: () => void
  close = vi.fn()
  constructor(public url: string) {
    super()
    Stream.current = this
  }
  send(event: string, item: { cursor: string }) {
    this.dispatchEvent(new MessageEvent(event, { data: JSON.stringify(item), lastEventId: item.cursor }))
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

const study: Target = { kind: 'study', id: fixtures.sealedProgress.data.study_id }
const run: Target = { kind: 'run', id: fixtures.developmentSnapshot.run_id }
const owner: Session = { subject_id: 'one', role: 'researcher' }
function setup() {
  vi.useFakeTimers()
  vi.stubGlobal('EventSource', Stream)
  return vi.fn<(now: Progress) => void>()
}

describe('managed progress', () => {
  it('keeps absolute checkpoint counts across recovery, throttling and reconnection', async () => {
    const updates = setup()
    vi.spyOn(api, 'run').mockResolvedValueOnce(fixtures.developmentSnapshot as Snapshot)
      .mockResolvedValue(fixtures.developmentRecovery.data as Snapshot)
    const stop = watchProgress(run, updates)
    await vi.advanceTimersByTimeAsync(0)
    const old = Stream.current
    old.onopen?.()
    old.send('progress', fixtures.developmentReceipt.data)
    old.send('progress', fixtures.developmentReceipt.data)
    expect(updates.mock.lastCall?.[0].value?.completed).toBe(1)
    old.send('progress', fixtures.developmentRecovery.data)
    expect(updates.mock.lastCall?.[0].value?.status).toBe('RECOVERING')
    old.onerror?.()
    expect(old.close).toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1000)
    expect(Stream.current.url).toContain('?after=' + fixtures.developmentRecovery.data.cursor)
    old.send('terminal', fixtures.developmentTerminal.data)
    expect(updates.mock.lastCall?.[0].value?.completed).toBe(1)
    Stream.current.send('progress', fixtures.developmentThrottle.data)
    expect(updates.mock.lastCall?.[0].value?.transition).toBe('THROTTLED')
    Stream.current.send('terminal', fixtures.developmentTerminal.data)
    expect(updates.mock.lastCall?.[0]).toMatchObject({ phase: 'terminal', value: { completed: 2 } })
    expect(Stream.current.close).toHaveBeenCalled()
    stop()
  })

  it('resets from a fresh snapshot, never from stale data, and rechecks a terminal study', async () => {
    const updates = setup()
    const read = vi.spyOn(api, 'study').mockResolvedValueOnce(fixtures.sealedProgress.data as Snapshot)
      .mockResolvedValueOnce(fixtures.sealedTerminal.data as Snapshot)
      .mockResolvedValueOnce(fixtures.disclosedSnapshot as Snapshot)
      .mockRejectedValue(new RequestError(403))
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    expect(updates.mock.lastCall?.[0].value).toMatchObject({ completed: 204, total: 300, status: 'NEEDS_REVIEW' })
    Stream.current.send('reset', fixtures.expiredCursor.data)
    await vi.advanceTimersByTimeAsync(0)
    expect(read).toHaveBeenCalledTimes(2)
    expect(updates.mock.lastCall?.[0]).toMatchObject({ phase: 'terminal', value: { visibility: 'SEALED_PROGRESS_ONLY' } })
    await vi.advanceTimersByTimeAsync(8000)
    expect(updates.mock.lastCall?.[0].value?.visibility).toBe('DISCLOSED')
    await vi.advanceTimersByTimeAsync(8000)
    expect(updates.mock.lastCall?.[0]).toEqual({ phase: 'denied' })
    stop()
  })

  it('drops all undeclared study fields and rejects wrong scopes', () => {
    const aggregate = fixtures.sealedProgress.data as Snapshot
    expect(snapshot(study, { ...aggregate, case_id: 'sensitive', transition: 'VERIFIED' })).toEqual(aggregate)
    expect(() => snapshot(run, aggregate)).toThrow()
    expect(() => snapshot(study, { ...aggregate, study_id: 'other' })).toThrow()
    expect(() => snapshot(study, { ...aggregate, completed: 301 })).toThrow()
  })
})

describe('active report version', () => {
  it.each(['expiry', 'revocation', 'session change', 'offline'])('clears on %s without waiting for an event', async reason => {
    setup()
    const grant: Disclosure = {
      scope: 'DISCLOSED', disclosure_id: 'd', report_digest: 'sha256:' + 'a'.repeat(64),
      expires_at: new Date(Date.now() + (reason === 'expiry' ? 1234 : 3600000)).toISOString(),
    }
    const me = vi.spyOn(api, 'session').mockResolvedValue(owner)
    const active = vi.spyOn(api, 'disclosures').mockResolvedValue({ items: [grant] })
    const updates = vi.fn()
    const stop = watchAccess(study.id, owner, updates)
    await vi.advanceTimersByTimeAsync(0)
    expect(updates).toHaveBeenLastCalledWith([grant])
    if (reason === 'session change') me.mockResolvedValue({ ...owner, subject_id: 'other' })
    if (reason === 'revocation') active.mockResolvedValue({ items: [] })
    if (reason === 'offline') active.mockRejectedValueOnce(new Error('offline'))
    await vi.advanceTimersByTimeAsync(reason === 'expiry' ? 1234 : 4000)
    expect(updates).toHaveBeenLastCalledWith([])
    stop()
    await vi.advanceTimersByTimeAsync(20000)
    expect(updates).toHaveBeenCalledTimes(2)
  })
})
