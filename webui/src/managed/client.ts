import type {
  Audit, CaseDetail, Coordinate, Disclosure, Job, Page, Pin, Preview, Registration, Report, Review,
  Session, Snapshot, Study, Target, Version,
} from './types'

const base = '/api/v1'
function path(id: string) {
  if (!id || id === '.' || id === '..') throw new Error('INVALID_PATH')
  return encodeURIComponent(id)
}

export class RequestError extends Error {
  constructor(public status: number) { super('REQUEST_FAILED') }
}

async function request<T>(route: string, signal?: AbortSignal, body?: object, match?: string): Promise<T> {
  const deadline = AbortSignal.timeout(body ? 90000 : 12000)
  const response = await fetch(base + route, {
    method: body ? 'POST' : 'GET',
    redirect: 'error', cache: 'no-store', credentials: 'same-origin', mode: 'same-origin', referrerPolicy: 'no-referrer',
    signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
    headers: {
      Accept: 'application/json',
      ...(body && { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() }),
      ...(match && { 'If-Match': match }),
    },
    body: body && JSON.stringify(body),
  })
  if (!response.ok) throw new RequestError(response.status)
  return response.json() as Promise<T>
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
  disclosures: (study: string, signal?: AbortSignal) =>
    request<Page<Disclosure>>('/disclosures?study_id=' + path(study), signal),
  async report(study: string, grant: Disclosure, signal?: AbortSignal) {
    if (!validGrant(grant)) throw new RequestError(403)
    const data = await request<Report>(`/studies/${path(study)}/report?${pin(grant)}`, signal)
    return checkRead(data, study, grant)
  },
  async inspect(study: string, grant: Disclosure, row: Coordinate, signal?: AbortSignal) {
    if (!validGrant(grant)) throw new RequestError(403)
    const query = pin(grant)
    query.set('repetition', String(row.repetition))
    const data = await request<CaseDetail>(`/runs/${path(row.run_id)}/cases/${path(row.case_id)}?${query}`, signal)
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
  approve: (body: object) => request<{ decision: string }>('/grants', undefined, body),
  reject: (id: string, body: object) => request<{ decision: string }>(`/registrations/${path(id)}/reject`, undefined, body),
  freeze: (body: object) => request<Version>('/reports', undefined, body),
  disclose: (body: object) => request<{ disclosure_id: string }>('/disclosures', undefined, body),
  revoke: (id: string, body: object) =>
    request<{ active: boolean }>(`/disclosures/${path(id)}/revoke`, undefined, body, '"disclosure-v1"'),
}

export function streamPath(target: Target, cursor: string) {
  const group = target.kind === 'run' ? 'runs' : 'studies'
  return `${base}/${group}/${path(target.id)}/events?after=${path(cursor)}`
}
