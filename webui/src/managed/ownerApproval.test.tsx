import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import fixtures from '../../../contracts/managed-progress-v1.json'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { api, RequestError } from './client'
import { OwnerPreview } from './ExecutionComparison'
import { snapshot, watchProgress, type Progress } from './progress'
import { ProgressView, ReviewPanel } from './ReviewPanel'
import type { Snapshot, StudySnapshot as Owner, Target } from './types'

const waiting = fixtures.awaitingApproval as Owner
const approved = fixtures.approvedBeforeStart.data as Owner
const running = { ...fixtures.sealedProgress.data as Owner, status: 'RUNNING' }
const study: Target = { kind: 'study', id: waiting.study_id }
const rejected: Owner = { ...waiting, approval_status: 'REJECTED' }
const revoked: Owner = { ...waiting, approval_status: 'REVOKED', subscription_allowed: false }
const expired: Owner = { ...revoked, approval_status: 'EXPIRED' }
const draft: Owner = { ...waiting, approval_status: 'UNREGISTERED' }
const incompatible = fixtures.approvedWithConflict as Owner

const render = (value: Owner) => renderToStaticMarkup(
  <LocaleProvider><ProgressView progress={{ phase: 'polling', value }} /></LocaleProvider>,
)

function setup() {
  vi.useFakeTimers()
  const opened = vi.fn()
  const close = vi.fn()
  vi.stubGlobal('EventSource', class extends EventTarget {
    constructor(url: string) { super(); opened(url) }
    close = close
  })
  const updates = vi.fn<(progress: Progress) => void>()
  return { updates, opened, close, read: vi.spyOn(api, 'study') }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('owner execution approval', () => {
  it.each([
    [draft, 'Registration required'],
    [waiting, 'Awaiting execution approval'],
    [rejected, 'Execution request rejected'],
    [approved, 'Approved · ready for manual start'],
    [incompatible, 'Approved · cannot start'],
    [revoked, 'Execution permission revoked'],
    [expired, 'Execution permission expired'],
    [{ ...waiting, approval_status: 'APPROVED' }, 'Start unavailable'],
  ] as const)('shows the owner decision for %s without exposing approval material', (value, expected) => {
    const raw = { ...value, grant_id: 'grant-id', reason: 'private-note', registration_id: 'reg-id',
      case_id: 'sealed-question', gold_answer: 'sealed-gold' }
    const clean = snapshot(study, raw) as Owner
    expect(clean).toEqual(value)
    const html = render(clean)
    expect(html).toContain(expected)
    expect(html).not.toMatch(/grant-id|private-note|reg-id|sealed-question|sealed-gold|<form|<button/)
    if (value !== waiting) expect(html).not.toContain('Awaiting execution approval')
    if (value.can_start) expect(html).toContain(approved.start_before)
    else expect(html).not.toMatch(/ready for manual start|You can start|<time/)
  })

  it('localizes rejection and keeps execution status visible after starting', () => {
    vi.stubGlobal('navigator', { languages: ['zh-CN'] })
    expect(render(rejected)).toContain('执行申请已驳回')
    expect(render(rejected)).not.toMatch(/待处理|等待执行审批|待手动启动/)
    expect(render(approved)).toContain('可通过控制面手动启动整批研究')
    expect(render(incompatible)).toContain('已批准，当前无法启动')
    expect(render(incompatible)).toContain('登记时的统计推断计划不符合当前要求')
    expect(render(incompatible)).not.toMatch(/待手动启动|可通过控制面手动启动|<time/)
    expect(render(running)).not.toMatch(/等待执行审批|待手动启动|<time/)
  })

  it('shows a safe, stable conflict after polling, refresh and a fresh owner session', async () => {
    const { read, updates, opened } = setup()
    read.mockResolvedValue({ ...incompatible, case_id: 'private' })
    for (let i = 0; i < 3; i++) {
      const stop = watchProgress(study, updates)
      await vi.advanceTimersByTimeAsync(4000)
      expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: incompatible })
      const html = render(updates.mock.lastCall![0].value as Owner)
      expect(html).toContain('INVALID_INFERENCE_PLAN')
      expect(html).toContain('register a new plan')
      expect(html).not.toMatch(/private|ready for manual start|<time/)
      stop()
      expect(vi.getTimerCount()).toBe(0)
    }
    expect(read).toHaveBeenCalledTimes(6)
    expect(opened).not.toHaveBeenCalled()
  })

  it('does not open owner-only content for a disclosure recipient', () => {
    const recipient = { subject_id: 'recipient', role: 'researcher' } as const
    const html = renderToStaticMarkup(<LocaleProvider>
      <ReviewPanel target={study} study={{ study_id: study.id, owned: false }} session={recipient} />
    </LocaleProvider>)
    expect(html).not.toMatch(/owner-preview|manual start|execution approval|Execution progress/)
  })

  it('opens the matching owner plan only while registration, review or manual start remains', () => {
    const preview = (progress: Owner) => renderToStaticMarkup(<LocaleProvider>
      <OwnerPreview study={{ study_id: study.id, owned: true }} progress={progress} />
    </LocaleProvider>)
    for (const value of [draft, waiting, approved]) expect(preview(value)).toContain('open=""')
    for (const value of [rejected, revoked, expired, running]) {
      expect(preview(value)).toContain('Review frozen execution plan')
      expect(preview(value)).not.toContain('open=""')
    }
    expect(preview({ ...waiting, study_id: 'another' })).toBe('')
  })

  it('rechecks before start without events and opens SSE only after a job appears', async () => {
    const { updates, read, opened, close } = setup()
    read.mockResolvedValueOnce(draft).mockResolvedValueOnce(waiting).mockResolvedValueOnce(approved)
      .mockResolvedValue(running)
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: draft })
    await vi.advanceTimersByTimeAsync(4000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: waiting })
    await vi.advanceTimersByTimeAsync(4000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: approved })
    expect(opened).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(4000)
    expect(opened).toHaveBeenCalledExactlyOnceWith(expect.stringContaining(running.cursor))
    expect(updates).toHaveBeenLastCalledWith({ phase: 'connecting', value: running })
    expect(vi.getTimerCount()).toBe(0)
    stop()
    expect(close).toHaveBeenCalledOnce()
  })

  it.each([[waiting, rejected, 'terminal'], [approved, revoked, 'readonly'], [approved, expired, 'readonly']] as const)(
    'stops checking a final or inactive batch', async (initial, final, phase) => {
      const { updates, read, opened } = setup()
      read.mockResolvedValueOnce(initial).mockResolvedValue(final)
      const stop = watchProgress(study, updates)
      await vi.advanceTimersByTimeAsync(60000)
      expect(updates).toHaveBeenLastCalledWith({ phase, value: final })
      expect(read).toHaveBeenCalledTimes(2)
      expect(opened).not.toHaveBeenCalled()
      expect(vi.getTimerCount()).toBe(0)
      stop()
    })

  it('clears readiness at the deadline even during a slow recheck', async () => {
    const { updates, read, opened } = setup()
    let finish!: (result: Snapshot) => void
    const current = { ...approved, start_before: new Date(Date.now() + 4500).toISOString() }
    read.mockResolvedValueOnce(current).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(4000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'polling', value: current })
    expect(read).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(500)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'loading' })
    finish(current)
    await vi.advanceTimersByTimeAsync(0)
    expect(updates.mock.lastCall?.[0]).toMatchObject({
      phase: 'readonly', value: { approval_status: 'EXPIRED', can_start: false, subscription_allowed: false },
    })
    expect(opened).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('discards stale readiness across a network outage or loss of access', async () => {
    const { updates, read } = setup()
    read.mockResolvedValueOnce(approved).mockRejectedValueOnce(new Error('offline')).mockRejectedValue(new RequestError(403))
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(4000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'reconnecting', value: undefined })
    await vi.advanceTimersByTimeAsync(1000)
    expect(updates).toHaveBeenLastCalledWith({ phase: 'denied' })
    expect(vi.getTimerCount()).toBe(0)
    stop()
  })

  it('cancels both the deadline and future checks on exit', async () => {
    const { updates, read } = setup()
    read.mockResolvedValue({ ...approved, start_before: new Date(Date.now() + 2500).toISOString() })
    const stop = watchProgress(study, updates)
    await vi.advanceTimersByTimeAsync(0)
    stop()
    expect(vi.getTimerCount()).toBe(0)
    updates.mockClear()
    await vi.advanceTimersByTimeAsync(60000)
    expect(read).toHaveBeenCalledOnce()
    expect(updates).not.toHaveBeenCalled()
  })

  it('rejects missing or contradictory approval claims', () => {
    for (const fields of [{ approval_status: undefined }, { approval_status: 'unknown' }, { can_start: 'true' },
      { subscription_allowed: false }, { approval_status: 'REJECTED' }, { approval_status: 'REVOKED' },
      { start_before: undefined }, { start_before: '2099' }, { status: 'STOPPED' }, { visibility: 'DISCLOSED' }]) {
      expect(() => snapshot(study, { ...approved, ...fields } as Owner)).toThrow(RequestError)
    }
    for (const value of [approved, waiting, rejected, revoked, running, { ...incompatible, start_before: approved.start_before }]) {
      expect(() => snapshot(study, { ...value, start_conflict: 'PROTOCOL_DRIFT' } as const)).toThrow(RequestError)
    }
    for (const reason of ['private-raw-value', 'UNKNOWN', null, {}]) {
      expect(() => snapshot(study, { ...incompatible, start_conflict: reason } as Owner)).toThrow(RequestError)
    }
  })
})
