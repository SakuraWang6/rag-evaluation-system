import { useCallback, useContext, useEffect, useRef, useState } from 'react'
import { ArrowUpRight, CheckCircle2, Clock3, KeyRound, LockKeyhole, Radio, RefreshCw, X } from 'lucide-react'
import { retainedGrant, sameGrant, watchAccess } from './access'
import { api, reportError, validGrant, type ReportErrorCode } from './client'
import { OwnerPreview, PlanConflict } from './ExecutionComparison'
import { watchProgress, type Progress } from './progress'
import { ReportView } from './ReportView'
import { Notice, Reference, SessionContext, shortId, useCopy, useDisclosedRead } from './shared'
import type { Disclosure, Session, Study, StudySnapshot, Target } from './types'

function startState(approval: StudySnapshot) {
  if (approval.approval_status !== 'APPROVED') return approval.approval_status
  if (approval.start_conflict) return 'INCOMPATIBLE'
  if (!approval.subscription_allowed || !approval.can_start || !approval.start_before) return 'UNAVAILABLE'
  return Date.parse(approval.start_before) > Date.now() ? 'APPROVED' : 'EXPIRED'
}

export function ProgressView({ progress, refresh }: { progress: Progress; refresh?: () => void }) {
  const { m, code, formatNumber, formatPercent, formatDate } = useCopy()
  const { value, phase } = progress
  if (!value) return <Notice failed={phase === 'denied'} text={code(phase)} />
  const { completed, total, status, visibility } = value
  const ratio = total ? completed / total : 0
  const dev = visibility === 'DEV'
  const sealed = visibility === 'SEALED_PROGRESS_ONLY'
  const beforeStart = !dev && status === 'PENDING' ? startState(value) : undefined
  const Marker = status === 'COMPLETED' ? CheckCircle2 : phase === 'live' ? Radio : Clock3
  return <>
    <section className="progress" aria-label={m('progress')}>
      <div className="row">
        <span className="overline">{dev ? m('development') : m('studyTitle')}</span>
        <span className="feed"><Marker size={16} />{code(phase)}</span>
      </div>
      <h2 aria-live="polite">{beforeStart ? m(`approval.${beforeStart}`) : code(status)}</h2>
      <Reference value={dev ? value.run_id : value.study_id} />
      {beforeStart && <p>{m(`start.${beforeStart}`)}</p>}
      {!dev && beforeStart === 'INCOMPATIBLE' && value.start_conflict && <PlanConflict reason={value.start_conflict} />}
      {!dev && beforeStart === 'APPROVED' && value.start_before &&
        <small>{m('expires')} · <time dateTime={value.start_before}>{formatDate(value.start_before)}</time></small>}
      <div className="counts" aria-live="polite">
        <span><strong>{formatNumber(completed)}</strong> / {formatNumber(total)}</span>
        <span>{m('completed')}</span>
        <b>{formatPercent(ratio, 1)}</b>
      </div>
      <progress max={total || 1} value={completed} aria-label={m('completed')} />
      {phase === 'readonly' && <div className="row">
        {!dev && !beforeStart && ['REVOKED', 'EXPIRED', 'UNAVAILABLE'].includes(value.approval_status)
          && <strong>{m(`approval.${value.approval_status}`)}</strong>}
        <p className="muted">{m('readOnlyHint')}</p>
        {refresh && <button type="button" onClick={refresh}><RefreshCw size={16} />{m('refreshStatus')}</button>}
      </div>}
      {status === 'NEEDS_REVIEW' && <p className="notice warning"><Clock3 size={18} />{m('needsReview')}</p>}
      {dev && <div className="receipts">
        {value.transition && <span>{m('last')} · <b>{code(value.transition)}</b></span>}
        {value.case_id && <span>{m('receipt')} · <code>{value.case_id} / {value.repetition}</code></span>}
        {status === 'RECOVERING' && <span>{m('recovery')}</span>}
        {value.transition === 'THROTTLED' && <span>{m('limited')}</span>}
      </div>}
    </section>
    {sealed && <div className="sealed">
      <LockKeyhole size={24} />
      <div><h3>{status === 'COMPLETED' ? m('pending') : m('sealed')}</h3><p>{m('sealedHint')}</p></div>
    </div>}
  </>
}

function OpenReport({ study, grant, close }: { study: string; grant: Disclosure; close: (error?: unknown) => void }) {
  const read = useCallback((signal: AbortSignal) => api.report(study, grant, signal), [study, grant])
  const report = useDisclosedRead(read, close)
  return report && validGrant(grant) ? <ReportView report={report} grant={grant} onDenied={close} /> : <Notice />
}

function Released({ study, session }: { study: string; session: Session }) {
  const { m, code, formatDate } = useCopy()
  const [grants, set] = useState<Disclosure[]>()
  const [selected, choose] = useState<Disclosure>()
  const sessionLost = useContext(SessionContext)?.invalidate
  const watch = useRef<ReturnType<typeof watchAccess>>(undefined)
  const [issue, setIssue] = useState<ReportErrorCode>()
  const close = useCallback((error?: unknown) => {
    choose(undefined)
    const reason = reportError(error)
    setIssue(reason)
    if (!reason) watch.current?.denied(error, selected)
  }, [selected])
  useEffect(() => {
    watch.current = watchAccess(study, session, list => {
      set(list)
      choose(current => retainedGrant(current, list))
    }, sessionLost)
    return watch.current
  }, [study, session, sessionLost])

  if (!grants) return <Notice />
  if (!grants.length) return <Notice failed text={m('restricted')} />
  const active = retainedGrant(selected, grants)
  return <section className="released">
    <div className="heading"><KeyRound size={19} /><h3>{m('approvedVersions')}</h3><b>{m('disclosed')}</b></div>
    {grants.map(item => {
      const opened = active && sameGrant(item, active)
      return <div key={item.disclosure_id} className="grant">
        <div><code title={item.report_digest}>{shortId(item.report_digest)}</code>
          <small>{m('expires')} · {formatDate(item.expires_at)}</small></div>
        <button type="button" className={opened ? '' : 'primary'} onClick={() => {
          setIssue(undefined)
          choose(opened ? undefined : item)
        }}>
          {m(opened ? 'clear' : 'open')}{opened ? <X size={15} /> : <ArrowUpRight size={16} />}
        </button>
      </div>
    })}
    {issue && <Notice failed text={code(issue)} />}
    {active && <OpenReport key={active.disclosure_id} study={study} grant={active} close={close} />}
  </section>
}

export function ReviewPanel({ target, study, session }: { target: Target; study?: Study; session?: Session }) {
  const { m } = useCopy()
  const [progress, set] = useState<Progress>({ phase: 'loading' })
  const [revision, refresh] = useState(0)
  const { kind, id } = target
  const shared = kind === 'study' && (study?.owned !== true || study.study_id !== id)
  const allowed = kind === 'run' || session?.role === 'researcher'
  const current = progress.value
  useEffect(() => {
    if (allowed && !shared) return watchProgress({ kind, id }, set)
  }, [kind, id, shared, allowed, revision])
  if (!allowed) return <Notice failed />
  return <>
    {shared ? <div className="progress"><h2>{m('sharedTitle')}</h2><Reference value={id} /></div>
      : <ProgressView progress={progress} refresh={() => refresh(n => n + 1)} />}
    {!shared && kind === 'study' && study && current?.study_id === id
      && <OwnerPreview key={`${current.approval_status}-${current.can_start}`} study={study} progress={current} />}
    {session && kind === 'study' && (shared || progress.value?.visibility === 'DISCLOSED')
      && <Released study={id} session={session} />}
  </>
}
