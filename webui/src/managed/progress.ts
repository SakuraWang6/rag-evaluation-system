import { api, RequestError, streamPath } from './client'
import { startConflicts, type Snapshot, type StudyApproval, type Target } from './types'

type Phase = 'loading' | 'connecting' | 'live' | 'reconnecting' | 'polling' | 'terminal' | 'readonly' | 'denied'
export type Progress = { phase: Phase; value?: Snapshot }
const streamEnds = new Set(['COMPLETED', 'CANCELLED', 'FAILED', 'STOPPED', 'STOPPED_PENDING_REVIEW'])
const approvals = new Set<StudyApproval['approval_status']>([
  'UNREGISTERED', 'PENDING', 'REJECTED', 'APPROVED', 'REVOKED', 'EXPIRED', 'UNAVAILABLE',
])

function terminal(value: Snapshot) {
  return streamEnds.has(value.status) || (value.visibility !== 'DEV' && value.approval_status === 'REJECTED')
}

export function snapshot(target: Target, raw: Snapshot): Snapshot {
  const { status, completed, total, cursor, visibility } = raw
  if (raw.schema_version !== 1 || !Number.isSafeInteger(total) || !Number.isSafeInteger(completed)
    || completed < 0 || total < completed || !/^[A-Z_]{1,40}$/.test(status)
    || typeof cursor !== 'string' || !cursor.startsWith('ev1_')) throw new Error('INVALID_SNAPSHOT')
  const common = { schema_version: 1 as const, completed, total, status, cursor }
  // Only aggregate fields survive on a study, including after approval.
  if (target.kind === 'study' && raw.study_id === target.id
    && (visibility === 'SEALED_PROGRESS_ONLY' || visibility === 'DISCLOSED')
    && typeof raw.subscription_allowed === 'boolean') {
    const { approval_status, can_start, start_before, start_conflict, subscription_allowed } = raw
    const prestart = status === 'PENDING'
    const blocked = ['REVOKED', 'EXPIRED', 'UNAVAILABLE'].includes(approval_status)
    if (!approvals.has(approval_status) || typeof can_start !== 'boolean'
      || (prestart && (completed !== 0 || visibility !== 'SEALED_PROGRESS_ONLY'))
      || (!prestart && ['UNREGISTERED', 'PENDING', 'REJECTED'].includes(approval_status))
      || (blocked && subscription_allowed) || (!can_start && start_before !== undefined)) throw new RequestError(403)
    const aggregate = { ...common, visibility, study_id: target.id, subscription_allowed, approval_status, can_start }
    if (start_conflict !== undefined) {
      if (!prestart || approval_status !== 'APPROVED' || can_start || !startConflicts.includes(start_conflict)) {
        throw new RequestError(403)
      }
      return { ...aggregate, start_conflict }
    }
    if (!can_start) return aggregate
    if (!prestart || !subscription_allowed || approval_status !== 'APPROVED' || typeof start_before !== 'string'
      || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z$/.test(start_before)
      || !Number.isFinite(Date.parse(start_before))) throw new RequestError(403)
    // A response may reach the browser after the batch's earliest expiry.
    if (Date.parse(start_before) <= Date.now()) {
      return { ...aggregate, approval_status: 'EXPIRED', can_start: false, subscription_allowed: false }
    }
    return { ...aggregate, start_before }
  }
  if (target.kind === 'run' && raw.run_id === target.id && visibility === 'DEV') {
    return { ...common, visibility, run_id: target.id, transition: raw.transition, case_id: raw.case_id, repetition: raw.repetition }
  }
  throw new RequestError(403)
}

export function watchProgress(target: Target, update: (progress: Progress) => void) {
  const controller = new AbortController()
  const { signal } = controller
  let stream: EventSource | undefined
  let value: Snapshot | undefined
  let timer: ReturnType<typeof setTimeout>
  let expiry: ReturnType<typeof setTimeout>
  let failures = 0
  function close() {
    stream?.close()
    stream = undefined
    clearTimeout(timer)
  }
  function failed(error?: unknown) {
    if (signal.aborted) return
    close()
    clearTimeout(expiry)
    if (error instanceof RequestError && [401, 403, 404].includes(error.status)) {
      value = undefined
      update({ phase: 'denied' })
      return
    }
    // Native reconnect cannot distinguish an expired scope from a broken link.
    // Re-read the authorized resource on each new connection.
    if (value?.visibility === 'DISCLOSED' || value?.status === 'PENDING') value = undefined
    timer = setTimeout(refresh, Math.min(15000, 1000 * 2 ** failures++))
    update({ phase: 'reconnecting', value })
  }
  function show(next: Snapshot) {
    clearTimeout(expiry)
    value = next
    // The owner can still read an aggregate after revocation or expiry.
    // Its read permission alone never authorizes an event stream or polling.
    if (next.subscription_allowed === false) {
      close()
      update({ phase: 'readonly', value })
      return false
    }
    // Approval can change before jobs exist. A receipt or publication review
    // can also change the aggregate after cancellation ends the stream.
    if (next.visibility !== 'DEV' && (next.status === 'STOPPED_PENDING_REVIEW'
      || (next.status === 'PENDING' && next.approval_status !== 'REJECTED'))) {
      close()
      failures = 0
      const remaining = next.start_before ? Date.parse(next.start_before) - Date.now() : Infinity
      if (next.can_start) {
        // Keep the deadline active even while a recheck is in flight.
        expiry = setTimeout(() => {
          value = undefined
          update({ phase: 'loading' })
        }, Math.min(remaining, 2_147_483_647))
      }
      timer = setTimeout(refresh, Math.min(4000, remaining))
      update({ phase: 'polling', value })
      return false
    }
    if (!terminal(next)) return true
    close()
    failures = 0
    // A sealed completion may receive a separate, later approval.
    if (target.kind === 'study' && next.status === 'COMPLETED') timer = setTimeout(refresh, 8000)
    update({ phase: 'terminal', value })
    return false
  }
  async function refresh() {
    close()
    if (signal.aborted) return
    try {
      const next = snapshot(target, await api[target.kind](target.id, signal))
      if (signal.aborted || !show(next)) return
      update({ phase: 'connecting', value })
      const current = new EventSource(streamPath(target, next.cursor))
      stream = current
      current.onopen = () => {
        if (stream !== current) return
        failures = 0
        update({ phase: 'live', value })
      }
      current.onerror = () => { if (stream === current) failed() }
      current.addEventListener('reset', event => {
        if (stream !== current) return
        if (target.kind === 'study') {
          try {
            const reset = snapshot(target, JSON.parse((event as MessageEvent).data))
            if (reset.subscription_allowed === false) {
              show(reset)
              return
            }
          } catch (error) { failed(error); return }
        }
        update({ phase: 'reconnecting' })
        void refresh()
      })
      for (const name of ['progress', 'terminal']) {
        current.addEventListener(name, (event) => {
          if (stream !== current) return
          try {
            const { data, lastEventId } = event as MessageEvent
            const item = snapshot(target, JSON.parse(data))
            if (item.cursor !== lastEventId || (name === 'terminal') !== terminal(item)) throw new Error()
            if (show(item)) update({ phase: 'live', value })
          } catch (error) { failed(error) }
        })
      }
    } catch (error) {
      failed(error)
    }
  }
  update({ phase: 'loading' })
  void refresh()
  return () => { controller.abort(); close(); clearTimeout(expiry) }
}
