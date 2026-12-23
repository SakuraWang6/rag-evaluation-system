import { api, validGrant } from './client'
import type { Disclosure, Session } from './types'

export const sameSubject = (a: Session, b: Session) => a.role === b.role && a.subject_id === b.subject_id
export const sameGrant = (a: Disclosure, b: Disclosure) => a.disclosure_id === b.disclosure_id
  && a.report_digest === b.report_digest && a.expires_at === b.expires_at

/** Liveness is independent of job events, which stop on terminal status.
 * Fail closed at the earliest local deadline even if the server stalls. */
export function watchAccess(study: string, session: Session, update: (grants: Disclosure[]) => void) {
  let grants: Disclosure[] = []
  const controller = new AbortController()
  let poll: ReturnType<typeof setTimeout>
  let expiry: ReturnType<typeof setTimeout>
  function publish(next: Disclosure[]) {
    clearTimeout(expiry)
    grants = next.filter(grant => validGrant(grant))
    update(grants)
    if (grants.length) {
      const until = Math.min(...grants.map(grant => Date.parse(grant.expires_at))) - Date.now()
      expiry = setTimeout(() => publish(grants), Math.max(0, Math.min(2147483647, until)))
    }
  }
  async function refresh() {
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(4000)])
      const [me, result] = await Promise.all([api.session(signal), api.disclosures(study, signal)])
      if (controller.signal.aborted) return
      if (!sameSubject(session, me)) return publish([])
      publish(result.items)
    } catch {
      if (!controller.signal.aborted) publish([])
    }
    if (!controller.signal.aborted && grants.length) poll = setTimeout(refresh, 4000)
  }
  void refresh()
  return () => {
    controller.abort()
    clearTimeout(expiry)
    clearTimeout(poll)
  }
}
