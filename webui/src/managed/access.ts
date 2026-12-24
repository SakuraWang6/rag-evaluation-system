import { api, RequestError, validGrant } from './client'
import type { Disclosure, Session } from './types'

export const sameSubject = (a: Session, b: Session) => a.role === b.role && a.subject_id === b.subject_id
export const sameGrant = (a: Disclosure, b: Disclosure) => a.disclosure_id === b.disclosure_id
  && a.report_digest === b.report_digest && a.expires_at === b.expires_at

// A fresh grant list can retain a selection but never open a report on its own.
export function retainedGrant(selected: Disclosure | undefined, grants: Disclosure[]) {
  return selected && validGrant(selected) && grants.some(item => sameGrant(item, selected)) ? selected : undefined
}

const interval = 4_000
const maxDelay = 32_000

export function retryableRead(error: unknown) {
  return !(error instanceof RequestError) || error.status >= 500 || [408, 429].includes(error.status)
}

// The session can change while a disclosure, report or case is in flight.
// Rejection by /session invalidates the entire workspace.
export async function verifySession(expected: Session, signal: AbortSignal) {
  signal.throwIfAborted()
  const me = await api.session(signal).catch(error => {
    if (retryableRead(error)) throw error
    throw new RequestError(401)
  })
  signal.throwIfAborted()
  if (!me || !sameSubject(expected, me)) throw new RequestError(401)
}

/** A confirmed empty list or a changed subject ends this watcher,
 * independently of job progress and its terminal events. */
export function watchAccess(study: string, session: Session, update: (grants: Disclosure[]) => void,
  sessionLost?: () => void) {
  const rejected = new Set<string>()
  const eligible = (grant: Disclosure) => !rejected.has(grant.disclosure_id) && validGrant(grant)
  let stopped = false
  let delay = interval
  let grants: Disclosure[] = []
  let request: AbortController | undefined
  let timer: ReturnType<typeof setTimeout>
  let expiry: ReturnType<typeof setTimeout>

  function stop() {
    stopped = true
    request?.abort()
    clearTimeout(timer)
    clearTimeout(expiry)
  }

  function publish(next: Disclosure[], stopIfEmpty = true) {
    clearTimeout(expiry)
    grants = next.filter(eligible)
    if (grants.length) {
      const until = Math.min(...grants.map(grant => Date.parse(grant.expires_at))) - Date.now()
      expiry = setTimeout(() => publish(grants), Math.max(0, Math.min(2147483647, until)))
    } else if (stopIfEmpty) {
      stop()
    }
    update(grants)
  }

  function retry() {
    request?.abort()
    clearTimeout(timer)
    timer = setTimeout(refresh, delay)
    delay = Math.min(maxDelay, delay * 2)
    publish([], false)
  }

  // A report or case denial supersedes even a pending successful list read.
  function denied(error?: unknown, selected?: Disclosure) {
    if (stopped) return
    if (error !== undefined && retryableRead(error)) return retry()
    if (selected && error instanceof RequestError && (error.status === 403 || error.status === 404)) {
      // Grants are independent even when they refer to the same report.
      // Recheck the remaining candidates before offering any of them again.
      rejected.add(selected.disclosure_id)
      if (grants.some(eligible)) return retry()
    }
    publish([])
    if (error instanceof RequestError && (error.status === 401 || error.status === 412)) sessionLost?.()
  }

  async function refresh() {
    request = new AbortController()
    const { signal } = request
    // The timeout also invalidates a late result if the transport ignores abort.
    timer = setTimeout(retry, interval)
    try {
      await verifySession(session, signal)
      if (signal.aborted) return
      // The request itself must belong to this recipient, even if two
      // surrounding session checks both see the original account.
      const { items } = await api.disclosures(study, signal, session.subject_id)
      if (signal.aborted) return
      const available = items.filter(eligible)
      if (!available.length) return publish([])
      // Apply removals immediately, even if the final identity check stalls.
      const byId = new Map(available.map(item => [item.disclosure_id, item]))
      const retained = grants.filter(grant => {
        const next = byId.get(grant.disclosure_id)
        return next && sameGrant(grant, next)
      })
      if (retained.length !== grants.length) publish(retained, false)
      await verifySession(session, signal)
      if (signal.aborted) return
      clearTimeout(timer)
      delay = interval
      publish(available)
      if (!stopped) timer = setTimeout(refresh, interval)
    } catch (error) {
      if (!signal.aborted) denied(error)
    }
  }
  void refresh()
  return Object.assign(stop, { denied })
}
