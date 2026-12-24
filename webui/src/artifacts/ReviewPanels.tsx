import { useEffect, useState } from 'react'
import { CircleAlert } from 'lucide-react'
import { api, ApiRequestError } from '../api'
import { ErrorBanner, StateMark } from '../components/feedback'
import { Button, Surface } from '../components/primitives'
import { localizeEnumKey, type MessageKey } from '../i18n'
import { useLocale } from '../i18n/context'
import type {
  AnswerSupportReviewDecision, CaseReviewDecision, CaseReviewOverlay, ReviewUnavailableReason,
  RunReviewSummary, SemanticReviewBatchStatus,
} from '../types'
import { canRequestSemanticReview } from './presentation'

function ReviewHistory({ decisions }: { decisions: Array<CaseReviewDecision | AnswerSupportReviewDecision> }) {
  const { t, formatDate } = useLocale()
  if (!decisions.length) return null
  return <details className="case-review-history">
    <summary>{t('artifact.review.history', { count: decisions.length })}</summary>
    <ol>{[...decisions].reverse().map(decision => <li key={decision.revision}>
      <div>
        <StateMark state={decision.verdict} />
        <b>{t(decision.source === 'human' ? 'artifact.review.sourceHuman' : 'artifact.review.sourceLlm')}</b>
        <time>{formatDate(decision.created_at)}</time>
      </div>
      {decision.note && <p>{decision.note}</p>}
      <small>{decision.reviewer}{decision.model && ' · ' + decision.model}</small>
    </li>)}</ol>
  </details>
}

export const reasonLabels: Record<ReviewUnavailableReason, MessageKey> = {
  answer_unavailable: 'artifact.review.noAnswer',
  context_unobserved: 'artifact.review.contextUnobserved',
  context_empty: 'artifact.review.contextEmpty',
  context_incomplete: 'artifact.review.contextIncomplete',
  context_content_missing: 'artifact.review.contextContentMissing',
}

export function SupportCoverage({ coverage }: { coverage: RunReviewSummary['answer_support']['coverage'] }) {
  const { t, formatPercent } = useLocale()
  const rate = coverage.supported_rate === null ? '—' : formatPercent(coverage.supported_rate, 1)
  const reasons = Object.entries(coverage.unavailable_reasons).filter(([, count]) => count > 0)
  return <>
    <p>{t('artifact.review.supportCoverage', { eligible: coverage.eligible, judged: coverage.judged, rate })}</p>
    <small>{t('artifact.review.supportDenominator')}</small>
    {reasons.map(([reason, count]) => <p key={reason}>{t(reasonLabels[reason as ReviewUnavailableReason])} × {count}</p>)}
  </>
}

export function BatchProgress({ batch }: { batch: SemanticReviewBatchStatus }) {
  const { t } = useLocale()
  const label = localizeEnumKey(batch.state)
  return <p>{t('artifact.review.batchProgress', {
    state: label ? t(label) : batch.state, processed: batch.processed_count,
    count: batch.candidate_count, errors: batch.error_count,
  })}</p>
}

function BatchControls({ runId, axis, batch, local, remote, onReviewed }: {
  runId: string; axis: 'answer-correctness' | 'answer-support'; batch?: SemanticReviewBatchStatus
  local: boolean; remote: boolean; onReviewed: () => void
}) {
  const { t } = useLocale()
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<MessageKey | null>(null)
  const [error, setError] = useState('')
  const active = batch?.state === 'queued' || batch?.state === 'running' || batch?.state === 'cancelling'
  const retry = batch?.state === 'completed_with_errors' || batch?.state === 'cancelled'
  const id = batch?.batch_id
  const hasId = typeof id === 'number' && Number.isSafeInteger(id) && id > 0
  const mayStart = local && !remote && ((retry && hasId) || batch?.state === 'not_started' || batch?.state === 'not_configured')
  const label = axis === 'answer-correctness'
    ? retry ? 'artifact.review.retryCorrectnessBatch' : 'artifact.review.startCorrectnessBatch'
    : retry ? 'artifact.review.retrySupportBatch' : 'artifact.review.startSupportBatch'

  const submit = async () => {
    if (busy || (active ? !hasId || batch.state === 'cancelling' : !mayStart)) return
    if (!active && !window.confirm(t(retry ? 'artifact.review.retryLocalConfirm' : 'artifact.review.batchLocalConfirm'))) return
    setBusy(true)
    setNotice(null)
    setError('')
    try {
      if (active) {
        if (hasId) await api.cancelSemanticReview(runId, axis, id)
      } else {
        const { accepted } = await api.startSemanticReviewBatch(runId, axis, retry && hasId ? id : undefined)
        setNotice(accepted ? 'artifact.review.batchAccepted' : 'artifact.review.batchUnchanged')
      }
      onReviewed()
    } catch (cause) {
      if (cause instanceof ApiRequestError && cause.status === 409) setNotice('artifact.review.batchConflict')
      else setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setBusy(false)
    }
  }

  return <>
    {active
      ? <Button variant="quiet" disabled={busy || !hasId || batch.state === 'cancelling'} onClick={() => void submit()}>
        {t(busy || batch.state === 'cancelling' ? 'artifact.review.cancelling' : 'artifact.review.cancelBatch')}
      </Button>
      : <Button variant="quiet" title={remote ? t('artifact.review.batchLocalOnly') : undefined}
        disabled={busy || !mayStart} onClick={() => void submit()}>{t(busy ? 'artifact.review.llmRunning' : label)}</Button>}
    {notice && <small role="status">{t(notice)}</small>}
    {error && <ErrorBanner message={error} />}
  </>
}

type Assistant = { enabled: boolean; remote: boolean; reason: string }
type ReviewProps = { overlay: CaseReviewOverlay | null; summary: RunReviewSummary | null; onReviewed: () => void }

export function ReviewPanels(props: ReviewProps) {
  const { t } = useLocale()
  const [reviewer, setReviewer] = useState('local-reviewer')
  const [reviewAssist, setReviewAssist] = useState<Assistant>({
    enabled: false, remote: false, reason: t('artifact.review.llmConfigLoading'),
  })

  useEffect(() => {
    let active = true
    void api.llmConfig().then((config) => {
      if (!active) return
      const binding = config.bindings.find((item) => item.stage === 'review_assist')
      const provider = config.providers.find((item) => item.provider_id === binding?.provider_id)
      const resolvedModel = binding?.model || provider?.model
      const reason = !binding?.enabled
        ? t('artifact.review.llmStageDisabled')
        : !provider?.enabled
          ? t('artifact.review.llmProviderDisabled')
          : provider.review_transport !== 'local' && provider.review_transport !== 'remote'
            ? t('artifact.review.llmTransportUnavailable')
            : provider.health_status !== 'healthy'
              ? t('artifact.review.llmProviderUnavailable')
              : !resolvedModel
                ? t('artifact.review.llmModelMissing')
                : ''
      setReviewAssist({ enabled: !reason, remote: provider?.review_transport === 'remote', reason })
    }).catch(() => { if (active) setReviewAssist({ enabled: false, remote: false, reason: t('artifact.review.llmConfigUnavailable') }) })
    return () => { active = false }
  }, [t])

  return <>
    {!props.overlay && <p>{t('artifact.review.overlayLoading')}</p>}
    <ReviewPanel {...props} axis="answer-correctness" assist={reviewAssist} reviewer={reviewer} setReviewer={setReviewer} />
    <ReviewPanel {...props} axis="answer-support" assist={reviewAssist} reviewer={reviewer} />
  </>
}

function ReviewPanel({ axis, overlay, summary, onReviewed, assist, reviewer, setReviewer }: ReviewProps & {
  axis: 'answer-correctness' | 'answer-support'; assist: Assistant; reviewer: string; setReviewer?: (name: string) => void
}) {
  const { t } = useLocale()
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState<'human' | 'llm' | ''>('')
  const [error, setError] = useState('')
  if (!overlay) return null

  const { run_id: run, case_id: id, repetition } = overlay
  const correctness = axis === 'answer-correctness'
  const outcome = correctness ? overlay.answer_correctness : overlay.answer_support
  const { reviewable, review, batch_status: batch, unavailable_reason: reason } = outcome
  const cases = correctness ? summary?.correctness.cases : summary?.answer_support.cases
  const canAskModel = canRequestSemanticReview(outcome)
  const pending = cases?.some(canRequestSemanticReview) ?? canAskModel
  const canVote = reviewable && !busy && !!reviewer.trim()

  const submit = async (action: 'llm' | 'positive' | 'negative' | 'uncertain') => {
    if (action === 'llm') {
      if (busy || !canAskModel || !assist.enabled) return
      if (!window.confirm(t(assist.remote ? 'artifact.review.llmRemoteConfirm' : 'artifact.review.llmLocalConfirm'))) return
    } else if (!canVote) return

    setBusy(action === 'llm' ? 'llm' : 'human')
    setError('')
    try {
      if (action === 'llm') {
        const request = correctness ? api.semanticReviewCase : api.semanticReviewAnswerSupport
        await request(run, id, repetition, assist.remote)
      } else {
        const author = { note, reviewer: reviewer.trim() }
        if (correctness) {
          const verdict = { positive: 'correct', negative: 'incorrect', uncertain: 'needs_review' } as const
          await api.reviewCase(run, id, repetition, { ...author, verdict: verdict[action] })
        } else {
          const verdict = { positive: 'supported', negative: 'unsupported', uncertain: 'needs_review' } as const
          await api.reviewAnswerSupport(run, id, repetition, { ...author, verdict: verdict[action] })
        }
        setNote('')
      }
      onReviewed()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setBusy('')
    }
  }

  return <Surface className="case-review-panel" tone="inset">
    <header><div>
      <span className="eyebrow">{t(correctness ? 'artifact.review.correctnessTitle' : 'artifact.review.supportTitle')}</span>
      <h4>{reason ? t(reasonLabels[reason]) : <>{t('artifact.review.effectiveVerdict')} <StateMark state={outcome.effective_verdict} /></>}</h4>
      {reason && reason !== 'answer_unavailable' && <p>{t('artifact.review.supportAuditOnly')}</p>}
      <BatchProgress batch={batch} />
    </div></header>
    <div className="case-review-panel__form">
      {setReviewer && <label>{t('artifact.review.reviewer')}
        <input disabled={!reviewable} value={reviewer} onChange={event => setReviewer(event.target.value)} />
      </label>}
      <label>{t('artifact.review.note')}
        <input disabled={!reviewable || !!busy} value={note} onChange={event => setNote(event.target.value)}
          placeholder={t('artifact.review.notePlaceholder')} />
      </label>
    </div>
    <div className="case-review-panel__actions">
      <BatchControls runId={run} axis={axis} batch={batch} local={assist.enabled && pending} remote={assist.remote} onReviewed={onReviewed} />
      <Button variant="quiet" disabled={!canAskModel || !assist.enabled || !!busy} onClick={() => void submit('llm')}>
        {t(busy === 'llm' ? 'artifact.review.llmRunning' : correctness ? 'artifact.review.llmCorrectness' : 'artifact.review.llmSupport')}
      </Button>
      <Button disabled={!canVote} onClick={() => void submit('positive')}>
        {t(correctness ? 'artifact.review.markCorrect' : 'artifact.review.markSupported')}
      </Button>
      <Button disabled={!canVote} onClick={() => void submit('negative')}>
        {t(correctness ? 'artifact.review.markIncorrect' : 'artifact.review.markUnsupported')}
      </Button>
      <Button variant="quiet" disabled={!canVote} onClick={() => void submit('uncertain')}>{t('artifact.review.markUncertain')}</Button>
    </div>
    {!assist.enabled && <p className="llm-review-availability"><CircleAlert size={13} />{assist.reason}</p>}
    {error && <ErrorBanner message={error} />}
    <ReviewHistory decisions={review.history} />
  </Surface>
}
