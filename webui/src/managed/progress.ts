import { api, RequestError, streamPath } from './client'
import type { Snapshot, Target } from './types'

type Phase = 'loading' | 'connecting' | 'live' | 'reconnecting' | 'terminal' | 'denied'
export type Progress = { phase: Phase; value?: Snapshot }
const terminal = new Set(['COMPLETED', 'CANCELLED', 'FAILED', 'STOPPED', 'STOPPED_PENDING_REVIEW'])

export function snapshot(target: Target, raw: Snapshot): Snapshot {
  const { status, completed, total, cursor, visibility } = raw
  if (raw.schema_version !== 1 || !Number.isSafeInteger(total) || !Number.isSafeInteger(completed)
    || completed < 0 || total < completed || !/^[A-Z_]{1,40}$/.test(status)
    || typeof cursor !== 'string' || !cursor.startsWith('ev1_')) throw new Error('INVALID_SNAPSHOT')
  const common = { schema_version: 1 as const, completed, total, status, cursor }
  // Only aggregate fields survive on a study, including after approval.
  if (target.kind === 'study' && raw.study_id === target.id
    && (visibility === 'SEALED_PROGRESS_ONLY' || visibility === 'DISCLOSED')) {
    return { ...common, visibility, study_id: target.id }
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
  let failures = 0
  function close() {
    stream?.close()
    stream = undefined
    clearTimeout(timer)
  }
  function retry() {
    close()
    // Native reconnect cannot distinguish an expired scope from a broken link.
    // Re-read the authorized resource on each new connection.
    if (value?.visibility === 'DISCLOSED') value = undefined
    update({ phase: 'reconnecting', value })
    timer = setTimeout(refresh, Math.min(15000, 1000 * 2 ** failures++))
  }
  function show(next: Snapshot) {
    value = next
    if (!terminal.has(next.status)) return true
    close()
    update({ phase: 'terminal', value })
    // A sealed completion may receive a separate, later approval.
    if (target.kind === 'study' && next.status === 'COMPLETED') timer = setTimeout(refresh, 8000)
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
      current.onerror = () => { if (stream === current) retry() }
      current.addEventListener('reset', () => {
        if (stream !== current) return
        update({ phase: 'reconnecting' })
        void refresh()
      })
      for (const name of ['progress', 'terminal']) {
        current.addEventListener(name, (event) => {
          if (stream !== current) return
          try {
            const { data, lastEventId } = event as MessageEvent
            const item = snapshot(target, JSON.parse(data))
            if (item.cursor !== lastEventId || (name === 'terminal') !== terminal.has(item.status)) throw new Error()
            if (show(item)) update({ phase: 'live', value })
          } catch { retry() }
        })
      }
    } catch (error) {
      if (signal.aborted) return
      if (error instanceof RequestError && [401, 403, 404].includes(error.status)) {
        value = undefined
        update({ phase: 'denied' })
      } else retry()
    }
  }
  update({ phase: 'loading' })
  void refresh()
  return () => { controller.abort(); close() }
}
