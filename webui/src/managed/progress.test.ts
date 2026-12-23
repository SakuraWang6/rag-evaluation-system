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
type StudySnapshot = Extract<Snapshot, { study_id: string }>
const pending: StudySnapshot = {
  ...fixtures.sealedProgress.data as StudySnapshot, completed: 0, total: 2, status: 'STOPPED_PENDING_REVIEW',
}
const stopped: StudySnapshot = { ...pending, status: 'STOPPED', completed: 1, cursor: fixtures.sealedTerminal.data.cursor }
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
    const aggregate = fixtures.sealedProgress.data as StudySnapshot
    expect(snapshot(study, { ...aggregate, case_id: 'sensitive', transition: 'VERIFIED' })).toEqual(aggregate)
    expect(() => snapshot(run, aggregate)).toThrow()
    expect(() => snapshot(study, { ...aggregate, study_id: 'other' })).toThrow()
    expect(() => snapshot(study, { ...aggregate, completed: 301 })).toThrow()
  })
})

describe('read-only study progress', () => {
  const readOnly = { ...pending, subscription_allowed: false }
  const running = { ...pending, status: 'RUNNING' }
  it.each(['RUNNING', 'STOPPED_PENDING_REVIEW', 'COMPLETED'])(
    'shows %s without a subscription or progress timer when only reads are allowed', async status => {
      const updates = setup()
      const open = vi.fn()
      vi.stubGlobal('EventSource', open)
      const value = { ...readOnly, status }
      const read = vi.spyOn(api, 'study').mockResolvedValue({ ...value, case_id: 'private' })
      const stop = watchProgress(study, updates)
      await vi.advanceTimersByTimeAsync(60000)
      expect(updates).toHaveBeenLastCalledWith({ phase: 'readonly', value })
      expect(open).not.toHaveBeenCalled()
      expect(read).toHaveBeenCalledTimes(1)
      expect(vi.getTimerCount()).toBe(0)
      stop()
    })

  it('does not reconnect after an SSE failure when GET is still permitted but streaming is revoked', async () => {
    const updates = setup()
    const value = { ...running, subscription_allowed: false }
    const read = vi.spyOn(api, 'study').mockResolvedValueOnce(running).mockResolvedValue(value)
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    const stream = Stream.current
    stream.onerror?.()
    await vi.advanceTimersByTimeAsync(60000)
    expect(stream.close).toHaveBeenCalledTimes(1)
    expect(Stream.current).toBe(stream)
    expect(read).toHaveBeenCalledTimes(2)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'readonly', value })
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it.each(['progress', 'terminal', 'reset'])('stops immediately on a read-only %s event', async event => {
    const updates = setup()
    const read = vi.spyOn(api, 'study').mockResolvedValue(running)
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    const stream = Stream.current
    const value = { ...readOnly, status: event === 'terminal' ? pending.status : running.status }
    stream.send(event, value)
    stream.onerror?.()
    await vi.advanceTimersByTimeAsync(60000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'readonly', value })
    expect(stream.close).toHaveBeenCalledTimes(1)
    expect(read).toHaveBeenCalledTimes(1)
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('stops the pending review timer without discarding a separate disclosure', async () => {
    const updates = setup()
    const value = { ...fixtures.disclosedSnapshot as StudySnapshot, subscription_allowed: false }
    const read = vi.spyOn(api, 'study').mockResolvedValueOnce(pending).mockResolvedValue(value)
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(60000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'readonly', value })
    expect(read).toHaveBeenCalledTimes(2)
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it.each([undefined, null, 'false', 1])('does not infer subscription rights for malformed scope %s', async allowed => {
    const updates = setup()
    const raw = { ...running, subscription_allowed: allowed } as unknown as Snapshot
    vi.spyOn(api, 'study').mockResolvedValue(raw)
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'denied' })
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })
})

describe('cancelled studies awaiting review', () => {
  it('polls only the aggregate after a receipt interruption and stops on the final count', async () => {
    const updates = setup()
    const open = vi.fn()
    vi.stubGlobal('EventSource', open)
    const read = vi.spyOn(api, 'study').mockResolvedValueOnce({ ...pending, case_id: 'private' })
      .mockResolvedValueOnce({ ...pending, transition: 'RECEIPT' })
      .mockResolvedValue({ ...stopped, run_id: 'private' })
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: pending })
    expect(vi.getTimerCount()).toBe(1)
    await vi.advanceTimersByTimeAsync(4000)
    expect(read).toHaveBeenCalledTimes(2)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: pending })
    expect(vi.getTimerCount()).toBe(1)
    await vi.advanceTimersByTimeAsync(4000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'terminal', value: stopped })
    expect(vi.getTimerCount()).toBe(0)
    await vi.advanceTimersByTimeAsync(60000)
    expect(read).toHaveBeenCalledTimes(3)
    expect(open).not.toHaveBeenCalled()
    stop()
  })

  it.each([['receipt', 0], ['publication', 1]] as const)(
    'closes the SSE session once and rechecks %s review even if counts stay the same', async (_, completed) => {
      const updates = setup()
      const active = { ...pending, status: 'RUNNING', completed }
      const read = vi.spyOn(api, 'study').mockResolvedValueOnce(active).mockResolvedValue(stopped)
      const stop = watchProgress(study, updates)
      await vi.advanceTimersByTimeAsync(0)
      const old = Stream.current
      old.onopen?.()
      const review = { ...pending, completed }
      const sensitive = { ...review, case_id: 'private', repetition: 1, transition: 'VERIFIED' }
      old.send('terminal', sensitive)
      old.send('terminal', sensitive)
      old.send('progress', active)
      old.onerror?.()
      expect(old.close).toHaveBeenCalledTimes(1)
      expect(vi.getTimerCount()).toBe(1)
      expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: review })
      await vi.advanceTimersByTimeAsync(4000)
      expect(read).toHaveBeenCalledTimes(2)
      expect(updates).toHaveBeenLastCalledWith({ phase: 'terminal', value: stopped })
      expect(vi.getTimerCount()).toBe(0)
      expect(Stream.current).toBe(old)
      stop()
    })

  it('uses a single retry after an offline check and cancels the next scheduled poll on exit', async () => {
    const updates = setup()
    const read = vi.spyOn(api, 'study').mockResolvedValueOnce(pending)
      .mockRejectedValueOnce(new Error('offline')).mockResolvedValue(pending)
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(4000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'reconnecting', value: pending })
    expect(vi.getTimerCount()).toBe(1)
    await vi.advanceTimersByTimeAsync(1000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: pending })
    expect(vi.getTimerCount()).toBe(1)
    stop()
    expect(vi.getTimerCount()).toBe(0)
    await vi.advanceTimersByTimeAsync(60000)
    expect(read).toHaveBeenCalledTimes(3)
  })

  it.each([401, 403, 404])('clears the panel and ends polling after HTTP %i', async status => {
    const updates = setup()
    const read = vi.spyOn(api, 'study').mockResolvedValueOnce(pending).mockRejectedValue(new RequestError(status))
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(60000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'denied' })
    expect(read).toHaveBeenCalledTimes(2)
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('also clears the panel when the terminal event belongs to a different scope', async () => {
    const updates = setup()
    const read = vi.spyOn(api, 'study').mockResolvedValue({ ...pending, status: 'RUNNING' })
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    const stream = Stream.current
    const other = { ...pending, study_id: 'another' }
    stream.send('terminal', other)
    expect(stream.close).toHaveBeenCalledTimes(1)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'denied' })
    expect(vi.getTimerCount()).toBe(0)
    expect(read).toHaveBeenCalledTimes(1)
    stop()
  })

  it('never overlaps reads and ignores a late response after the user switches studies', async () => {
    const updates = setup()
    let resolve!: (data: Snapshot) => void
    const other = { ...stopped, study_id: 'another' }
    const read = vi.spyOn(api, 'study').mockResolvedValueOnce(pending)
      .mockImplementationOnce(() => new Promise<Snapshot>(done => { resolve = done }))
      .mockResolvedValue(other)
    const leave = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(60000)
    expect(read).toHaveBeenCalledTimes(2)
    expect(vi.getTimerCount()).toBe(0)
    leave()
    expect(read.mock.calls[1][1]?.aborted).toBe(true)
    const stop = watchProgress({ kind: 'study', id: other.study_id }, updates)
    await vi.advanceTimersByTimeAsync(0)
    resolve(pending)
    await vi.advanceTimersByTimeAsync(60000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'terminal', value: other })
    expect(read).toHaveBeenCalledTimes(3)
    expect(vi.getTimerCount()).toBe(0)
    stop()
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
