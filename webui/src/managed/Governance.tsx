import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { ArrowRight, FileLock2, History } from 'lucide-react'
import { api } from './client'
import { projectExecution, visibleReason } from './comparison'
import { ExecutionComparison } from './ExecutionComparison'
import { Notice, Reference, shortId, useCopy, useRead } from './shared'
import { createSubmission, type BatchWrite, type Submission } from './submission'
import type { Audit, Registration, Review, Session, Version } from './types'

type FormProps = { label: string; children: ReactNode; blocked?: boolean; done?: () => void; batch?: BatchWrite }

export function FormControls({ label, children, blocked, done, batch, state }: FormProps & { state?: Submission }) {
  const { m } = useCopy()
  const pending = state?.phase === 'pending'
  if (state?.phase === 'saved') return <div className="receipt">
    <Notice text={m('saved')} /><Reference value={state.receipt} />
  </div>
  if (state?.phase === 'verify') return <>
    <Notice failed text={m(state.message)} />
    <button type="button" onClick={done}>{m('refreshDecision')}</button>
  </>
  return <>
    <fieldset disabled={pending}>
      {children}
      <label className="confirm"><input type="checkbox" required />{m('changeNote')}</label>
      <button type="submit" disabled={blocked || pending} className="primary">{label}</button>
      {blocked && <p className="explain">{m('blocked')}</p>}
      {state?.phase === 'failed' && <Notice failed text={m(state.message)} />}
    </fieldset>
    {batch && pending && <div className="row">
      <p role="status">{m(batch === 'approval' ? 'approving' : 'freezing')}</p>
      <button type="button" onClick={state.stop}>{m('stopWaiting')}</button>
    </div>}
  </>
}

function Form({ save, ...props }: FormProps & { save: (data: FormData, signal: AbortSignal) => Promise<string> }) {
  const [request] = useState(createSubmission)
  const [state, set] = useState<Submission>()
  useEffect(() => request.clear, [request])
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (props.blocked) return
    const data = new FormData(event.currentTarget)
    void request.submit(props.batch, signal => save(data, signal), next => {
      set(next)
      if (next.phase === 'saved') props.done?.()
    })
  }
  return <form autoComplete="off" onSubmit={submit}>
    <FormControls {...props} state={state} />
  </form>
}

const field = (form: FormData, name: string) => String(form.get(name) || '').trim()
const expiry = (form: FormData) => new Date(field(form, 'expires_at')).toISOString()

function Reason({ expires }: { expires?: boolean }) {
  const { m } = useCopy()
  return <>
    {expires && <label>{m('expiry')}<input name="expires_at" type="datetime-local" required /></label>}
    <label>{m('reason')}<input name="reason" required pattern=".*\S.*" /></label>
  </>
}

export function Custody() {
  const { m } = useCopy()
  return <>
    <div className="title"><h1>{m('freeze')}</h1></div>
    <section className="paper padded">
      <p>{m('freezeHint')}</p>
      <Form batch="freeze" label={m('freeze')} save={async (data, signal) => (await api.freeze({
        registration_id: field(data, 'registration_id'), registration_digest: field(data, 'registration_digest'),
      }, signal)).report_digest}>
        <label>{m('regId')}<input name="registration_id" required /></label>
        <label>{m('regDigest')}<input name="registration_digest" required pattern="sha256:[0-9a-f]{64}" /></label>
      </Form>
    </section>
  </>
}

export function canApprove(session: Session, review: Review, recipient?: string) {
  return session.role === 'approver' && session.subject_id !== review.registered_by
    && (!recipient || session.subject_id !== recipient.trim())
}

function Decision({ record, conflict, done }: { record: Registration; conflict: boolean; done: () => void }) {
  const { m, code } = useCopy()
  const [approve, choose] = useState(false)
  const { registration_id, registration_digest, exception_digest } = record
  return <section>
    <h3>{m('reviewExec')}</h3>
    <Form key={String(approve)} batch={approve ? 'approval' : undefined}
      label={m(approve ? 'approve' : 'reject')} done={done} save={async (data, signal) => {
      if (approve && conflict) throw new Error('PLAN_CONFLICT')
      const body = { registration_digest, reason: field(data, 'reason') }
      const result = approve ? await api.approve({
        ...body, registration_id, expires_at: expiry(data), exception_digest,
      }, signal) : await api.reject(registration_id, body)
      return code(result.decision)
    }}>
      <label>{m('decision')}<select value={approve ? 'approve' : 'reject'} onChange={e => choose(e.target.value === 'approve')}>
        <option value="reject">{m('reject')}</option><option value="approve" disabled={conflict}>{m('approve')}</option>
      </select></label>
      <Reason expires={approve} />
    </Form>
  </section>
}

export function ReviewActions({ record, review, versions, session, conflict, done }: {
  record: Registration; review: Review; versions: Version[]; session: Session; conflict: boolean; done: () => void
}) {
  const { m } = useCopy()
  if (!canApprove(session, review)) return <Notice text={m('blocked')} />
  if (record.decision === 'PENDING') return <Decision record={record} conflict={conflict} done={done} />
  if (conflict || record.decision !== 'APPROVED' || !versions.length) return null
  return <ReleaseForm review={review} session={session} versions={versions} done={done} />
}

function ReleaseForm({ session, review, versions, done }: {
  session: Session; review: Review; versions: Version[]; done: () => void
}) {
  const { formatDate, m, code } = useCopy()
  const [recipient, setRecipient] = useState('')
  const [pin, select] = useState('')
  return <section>
    <h3>{m('disclose')}</h3>
    <Form key={pin} label={m('disclose')} blocked={!canApprove(session, review, recipient)} done={done}
      save={async data => {
        if (!pin || !canApprove(session, review, recipient)) throw new Error()
        return (await api.disclose({
          registration_id: review.registration_id, subject_id: recipient.trim(), report_digest: pin,
          expires_at: expiry(data), reason: field(data, 'reason'),
        })).disclosure_id
      }}>
      <label>{m('selected')}<select value={pin} required onChange={e => select(e.target.value)}>
        <option value="">{m('choose')}</option>
        {versions.map(item => <option value={item.report_digest} key={item.report_digest}>
          {formatDate(item.frozen_at)} · {code(item.classification)} · {shortId(item.report_digest)}
        </option>)}
      </select></label>
      {pin && <Reference value={pin} />}
      <label>{m('subject')}<input required pattern=".*\S.*" maxLength={256} value={recipient} onChange={e => setRecipient(e.target.value)} /></label>
      <Reason expires />
    </Form>
  </section>
}

function Log({ registration, allowed, done }: { registration: string; allowed: boolean; done: () => void }) {
  const { m, code, formatDate } = useCopy()
  const [after, setAfter] = useState(0)
  const [rows, set] = useState<Audit[]>([])
  const load = useCallback((signal: AbortSignal) => api.audit(registration, after, signal), [registration, after])
  const { data, failed } = useRead(load)
  const [revoke, choose] = useState('')
  if (!data) return <Notice failed={failed} />
  const items = rows.concat(data.items)
  return <section>
    <div className="heading"><History size={18} /><h3>{m('audit')}</h3></div>
    <div className="table-scroll"><table>
      <thead><tr><th>{m('time')}</th><th>{m('actor')}</th><th>{m('action')}</th><th>{m('decision')}</th>
        <th>{m('reason')}</th><th>{m('pin')}</th></tr></thead>
      <tbody>{items.map(row => <tr key={row.audit_id}>
        <td title={row.occurred_at}>{formatDate(row.occurred_at)}</td><td>{row.actor_id}</td>
        <td>{row.action}
          {allowed && row.action === 'disclosure.approve' && row.decision === 'ALLOW' && row.resource_id
            && <button type="button" onClick={() => choose(row.resource_id!)}>{m('revoke')}</button>}
        </td>
        <td>{code(row.decision)}</td><td>{row.reason_code}</td>
        <td>{row.facts_digest ? <code title={row.facts_digest}>{shortId(row.facts_digest)}</code> : '—'}</td>
      </tr>)}</tbody>
    </table></div>
    {data.items.length === 200 && data.cursor && <button type="button" onClick={() => {
      set(items); setAfter(data.cursor!)
    }}>{m('more')}</button>}
    {revoke && <Form key={revoke} label={m('revoke')} done={done} save={async data => {
      await api.revoke(revoke, { reason: field(data, 'reason') })
      return revoke
    }}>
      <p>{m('disclosure')} · <Reference value={revoke} /></p><Reason />
    </Form>}
  </section>
}

function ReviewRecord({ session, review, reload }: { session: Session; review: Review; reload: () => void }) {
  const { m, code } = useCopy()
  const [revision, refresh] = useState(0)
  const done = () => refresh(n => n + 1)
  const load = useCallback(async (signal: AbortSignal) => {
    const record = await api.registration(review.registration_id, signal)
    const versions = review.reports_available ? (await api.versions(review.registration_id, signal)).items : []
    return { record, versions }
  }, [review])
  const { data, failed } = useRead(load)
  if (!data) return <Notice failed={failed} />
  const { record, versions } = data
  const independent = canApprove(session, review)
  const plan = projectExecution(record)
  return <div className="paper padded">
    <div className="heading"><FileLock2 size={19} /><h2>{m('immutable')}</h2></div>
    <dl className="identities">
      <dt>{m('by')}</dt><dd>{review.registered_by}</dd>
      <dt>{m('study')}</dt><dd><Reference value={record.study_id} /></dd>
      <dt>{m('regId')}</dt><dd><Reference value={record.registration_id} /></dd>
      <dt>{m('decision')}</dt><dd>{code(record.decision)}</dd>
    </dl>
    {record.exception_digest && <div className="warning">
      <h3>{m('exception')}</h3><p>{visibleReason(record.exception_reason) ?? m('plan.reasonHidden')}</p>
      <Reference value={record.reference_registration_id} /><Reference value={record.exception_digest} />
    </div>}
    <ExecutionComparison plan={plan} />
    <ReviewActions record={record} review={review} versions={versions} session={session}
      conflict={plan.conflict} done={reload} />
    <Log key={revision} registration={record.registration_id} allowed={independent} done={done} />
  </div>
}

export function Approvals({ session }: { session: Session }) {
  const { m, code } = useCopy()
  const [epoch, refresh] = useState(0)
  const history = useCallback((signal: AbortSignal) => api.history(signal), [epoch])
  const { data, failed } = useRead(history)
  const [id, choose] = useState('')
  if (!data) return <Notice failed={failed} />
  const current = data.items.find(item => item.registration_id === id) ?? data.items[0]
  return <>
    <div className="title"><h1>{m('registrations')}</h1></div>
    {!current ? <Notice text={m('empty')} /> : <div className="columns">
      <nav className="index" aria-label={m('registrations')}>
        <h2>{m('registrations')}<span>{data.items.length}</span></h2>
        {data.items.map(item => <button type="button" key={item.registration_id}
          aria-current={item === current} onClick={() => choose(item.registration_id)}>
          <span><small>{code(item.decision)}</small><code>{shortId(item.registration_id)}</code></span>
          <ArrowRight size={15} />
        </button>)}
      </nav>
      <ReviewRecord key={current.registration_id} review={current} session={session} reload={() => {
        choose(current.registration_id); refresh(n => n + 1)
      }} />
    </div>}
  </>
}
