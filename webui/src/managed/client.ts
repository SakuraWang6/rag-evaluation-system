import type {
  Audit, CaseDetail, Coordinate, Disclosure, Job, Page, Pin, Preview, Registration, Report, Review,
  Session, Snapshot, Study, Target, Version,
} from './types'

const base = '/api/v1'
function path(id: string) {
  if (!id || id === '.' || id === '..') throw new Error('INVALID_PATH')
  return encodeURIComponent(id)
}

const reportErrors = {
  REPORT_CAPACITY_EXCEEDED: 422, INVALID_REPORT_IDENTIFIER: 422, ENGINE_RESPONSE_TOO_LARGE: 502, REPORT_TIMEOUT: 504,
} as const
export type ReportErrorCode = keyof typeof reportErrors

export class RequestError extends Error {
  constructor(public status: number, public code?: ReportErrorCode) { super('REQUEST_FAILED') }
}

export function reportError(error: unknown) {
  return error instanceof RequestError ? error.code : undefined
}

async function failure(response: Response) {
  // Never display an arbitrary server message, including in a failed disclosure.
  if (response.status === 422 || response.status === 502 || response.status === 504) {
    const code = (await response.json().catch(() => null))?.code
    if (typeof code === 'string' && Object.hasOwn(reportErrors, code)
      && reportErrors[code as ReportErrorCode] === response.status) {
      return new RequestError(response.status, code as ReportErrorCode)
    }
  }
  return new RequestError(response.status)
}

// Approval, freezing and disclosed reads all revalidate a batch. Allow five
// minutes beyond the engine's two-hour call deadline, without extending a grant.
const batchTimeout = 125 * 60_000
type Options = { body?: object; match?: string; recipient?: string; batch?: 'approval' | 'report' }

// RFC 3986 unreserved characters only, matching UriUtils.encode on the server.
function recipientCondition(subject: string) {
  if (!subject) throw new RequestError(401)
  return encodeURIComponent(subject).replace(/[!'()*]/g, char => '%' + char.charCodeAt(0).toString(16).toUpperCase())
}

async function request<T>(route: string, signal?: AbortSignal, { body, match, recipient, batch }: Options = {}): Promise<T> {
  const deadline = AbortSignal.timeout(batch ? batchTimeout : body ? 90_000 : 12_000)
  try {
    const response = await fetch(base + route, {
      method: body ? 'POST' : 'GET',
      redirect: 'error', cache: 'no-store', credentials: 'same-origin', mode: 'same-origin', referrerPolicy: 'no-referrer',
      signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
      headers: {
        Accept: 'application/json',
        ...(body && { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() }),
        ...(match && { 'If-Match': match }),
        ...(recipient && { 'If-Disclosure-Recipient': recipient }),
      },
      body: body && JSON.stringify(body),
    })
    if (!response.ok) throw await failure(response)
    return await response.json()
  } catch (error) {
    if (batch && deadline.aborted && !signal?.aborted) {
      throw new RequestError(504, batch === 'report' ? 'REPORT_TIMEOUT' : undefined)
    }
    throw error
  }
}

const pin = (grant: Disclosure) => new URLSearchParams({
  disclosure_id: grant.disclosure_id, report_digest: grant.report_digest,
})

export function validGrant(grant: Disclosure, now = Date.now()) {
  return grant.scope === 'DISCLOSED' && !!grant.disclosure_id && /^sha256:[0-9a-f]{64}$/.test(grant.report_digest)
    && Date.parse(grant.expires_at) > now
}

function checkRead<T extends Pin>(data: T, study: string, grant: Disclosure) {
  if (data.study_id !== study || !data.registration_id || data.visibility !== 'DISCLOSED'
    || !validGrant(grant) || data.report_digest !== grant.report_digest) throw new RequestError(403)
  return data
}

export const api = {
  session: (signal?: AbortSignal) => request<Session>('/session', signal),
  jobs: (cursor?: string, signal?: AbortSignal) =>
    request<Page<Job>>('/jobs' + (cursor ? '?cursor=' + path(cursor) : ''), signal),
  studies: (signal?: AbortSignal) => request<Page<Study>>('/studies', signal),
  async preview(study: Study, signal?: AbortSignal) {
    if (study.owned !== true) throw new RequestError(403)
    const data = await request<Preview>(`/studies/${path(study.study_id)}/preview`, signal)
    if (data.study_id !== study.study_id || !/^sha256:[0-9a-f]{64}$/.test(data.preview_digest)) throw new RequestError(403)
    return data
  },
  run: (id: string, signal?: AbortSignal) => request<Snapshot>(`/runs/${path(id)}/progress`, signal),
  study: (id: string, signal?: AbortSignal) => request<Snapshot>(`/studies/${path(id)}`, signal),
  disclosures: (study: string, signal: AbortSignal | undefined, subject: string) =>
    request<Page<Disclosure>>('/disclosures?study_id=' + path(study), signal, { recipient: recipientCondition(subject) }),
  async report(study: string, grant: Disclosure, signal?: AbortSignal) {
    if (!validGrant(grant)) throw new RequestError(403)
    const data = await request<Report>(`/studies/${path(study)}/report?${pin(grant)}`, signal, { batch: 'report' })
    return checkRead(data, study, grant)
  },
  async inspect(study: string, grant: Disclosure, row: Coordinate, signal?: AbortSignal) {
    if (!validGrant(grant)) throw new RequestError(403)
    const query = pin(grant)
    query.set('repetition', String(row.repetition))
    const data = await request<CaseDetail>(`/runs/${path(row.run_id)}/cases/${path(row.case_id)}?${query}`, signal, { batch: 'report' })
    if (data.run_id !== row.run_id || data.case_id !== row.case_id || data.repetition !== row.repetition
      || data.domain !== row.domain || data.arm_code !== row.arm_code) throw new RequestError(403)
    return checkRead(data, study, grant)
  },
  history: (signal?: AbortSignal) => request<Page<Review>>('/registration-history', signal),
  async registration(id: string, signal?: AbortSignal) {
    const data = await request<Registration>('/registrations/' + path(id), signal)
    if (data.registration_id !== id || !/^sha256:[0-9a-f]{64}$/.test(data.registration_digest)) throw new RequestError(403)
    return data
  },
  versions: (id: string, signal?: AbortSignal) => request<Page<Version>>(`/registrations/${path(id)}/reports`, signal),
  audit: (id: string, after: number, signal?: AbortSignal) =>
    request<Page<Audit> & { cursor?: number }>(`/audit-logs?registration_id=${path(id)}&after=${after}`, signal),
  approve: (body: object, signal?: AbortSignal) =>
    request<{ decision: string }>('/grants', signal, { body, batch: 'approval' }),
  reject: (id: string, body: object) => request<{ decision: string }>(`/registrations/${path(id)}/reject`, undefined, { body }),
  freeze: (body: object, signal?: AbortSignal) => request<Version>('/reports', signal, { body, batch: 'report' }),
  disclose: (body: object) => request<{ disclosure_id: string }>('/disclosures', undefined, { body }),
  revoke: (id: string, body: object) =>
    request<{ active: boolean }>(`/disclosures/${path(id)}/revoke`, undefined, { body, match: '"disclosure-v1"' }),
}

export function streamPath(target: Target, cursor: string) {
  const group = target.kind === 'run' ? 'runs' : 'studies'
  return `${base}/${group}/${path(target.id)}/events?after=${path(cursor)}`
}
