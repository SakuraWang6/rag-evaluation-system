import { Eye, Plus, RefreshCw } from 'lucide-react'
import { ErrorBanner } from '../components/feedback'
import { Button, StatusBadge } from '../components/primitives'
import type { EvidenceHighlightGroup } from '../documents/FormalDocumentViewer'
import type { MessageKey } from '../i18n'
import { useLocale } from '../i18n/context'
import type { AlternativeEvidenceReview, CandidateQualityAssessment, HumanQualityDecision } from '../types'
import { buildHumanVerifiedDecision, requiredQualityDimensions } from './review'
import type { CandidateReviewForm } from './useCandidateReviews'

interface ReviewProps extends CandidateReviewForm {
  disabled: boolean
  onView: (highlights: EvidenceHighlightGroup[]) => void
  onAdd: (objectId: string) => void
  onApprove: (decision: HumanQualityDecision) => void
}

export function HumanReviewPanel(props: ReviewProps) {
  const { t } = useLocale()
  return <details className="human-quality-panel">
    <summary>{t('product.authoring.humanQualityTitle')}</summary>
    <div className="human-quality-panel__body">
      {props.error && <ErrorBanner message={props.error} />}
      {props.conflict && <p role="alert">{t('product.authoring.reviewConflict')}</p>}
      {props.refreshedCount !== undefined && <p role="status">{t('product.authoring.structuralQualityRefreshed', { count: props.refreshedCount })}</p>}
      {props.loading ? <p>{t('product.authoring.qualityLoading')}</p>
        : props.quality ? <Verification {...props} quality={props.quality} />
        : <div className="human-quality-panel__empty">
          <p>{t('product.authoring.loadQualityHint')}</p>
          <div>
            <Button onClick={props.onLoad}>{t('product.authoring.loadQuality')}</Button>
            <Button variant="primary" onClick={props.onRefresh}><RefreshCw size={13} />{t('product.authoring.refreshStructuralQuality')}</Button>
          </div>
        </div>}
    </div>
  </details>
}

function Verification({ quality, draft, disabled, onApprove, onChange: update, onView, onAdd }: ReviewProps & { quality: CandidateQualityAssessment }) {
  const { t } = useLocale()
  const { verified, reason, alternatives, selfReview } = draft
  const checked = requiredQualityDimensions.filter(dimension => verified[dimension])
  const equivalent = quality.alternative_candidates.some(item => alternatives[item.alternative_id]?.decision === 'equivalent')
  const ready = reason.trim() && checked.length === requiredQualityDimensions.length && !equivalent &&
    quality.alternative_candidates.every(({ alternative_id }) => {
      const review = alternatives[alternative_id]
      return review?.decision && review.reason.trim()
    })
  const approve = () => {
    if (disabled || selfReview || !ready) return
    onApprove(buildHumanVerifiedDecision(reason, quality.alternative_candidates, alternatives, checked))
  }
  const qualityReasonSummary = useQualityReasonSummary()
  return <>
    <AssessmentSummary quality={quality} />
    <fieldset className="quality-checklist">
      <legend>{t('product.authoring.qualityChecklist')}</legend>
      {requiredQualityDimensions.map(dimension => {
        const automated = quality.findings.find(finding => finding.dimension === dimension)
        return <label key={dimension}>
          <input type="checkbox" checked={verified[dimension] === true}
            onChange={event => update({ verified: { ...verified, [dimension]: event.target.checked } })} />
          <span><b>{t(`product.authoring.qualityDimension.${dimension}` as MessageKey)}</b>
            <small>{automated ? qualityReasonSummary(automated.reason) : t('product.authoring.independentVerification')}</small>
          </span>
        </label>
      })}
    </fieldset>
    {quality.alternative_candidates.length > 0 && <section className="alternative-review">
      <header><b>{t('product.authoring.alternativeEvidenceTitle')}</b><span>{quality.alternative_candidates.length}</span></header>
      {quality.alternative_candidates.map(({ alternative_id: id, canonical_object_id: objectId, rationale }) => {
        const review = alternatives[id]
        const change = (decision: AlternativeEvidenceReview['decision'], value: string) =>
          update({ alternatives: { ...alternatives, [id]: { decision, reason: value } } })
        return <article key={id}>
          <div><code>{objectId}</code><p>{qualityReasonSummary(rationale)}</p></div>
          <Button variant="quiet" onClick={() => onView([{ id, label: t('product.authoring.alternativeEvidence'), tone: 'near-miss', objectIds: [objectId] }])}>
            <Eye size={13} />{t('product.authoring.viewSourcePreview')}
          </Button>
          <label><span>{t('product.authoring.alternativeDecision')}</span>
            <select value={review?.decision ?? ''} onChange={event => change(event.target.value as AlternativeEvidenceReview['decision'], review?.reason ?? '')}>
              <option value="">{t('product.authoring.chooseDecision')}</option>
              <option value="not_equivalent">{t('product.authoring.notEquivalent')}</option>
              <option value="supporting_only">{t('product.authoring.supportingOnly')}</option>
              <option value="equivalent">{t('product.authoring.equivalent')}</option>
            </select>
          </label>
          <label><span>{t('product.authoring.reviewReason')}</span>
            <input value={review?.reason ?? ''} disabled={!review?.decision} onChange={event => change(review.decision, event.target.value)} />
          </label>
          {review?.decision === 'equivalent' && <Button onClick={() => onAdd(objectId)}><Plus size={13} />{t('product.authoring.addAlternativeToGold')}</Button>}
        </article>
      })}
    </section>}
    <label className="human-quality-reason">
      <span>{t('product.authoring.verificationReason')}</span>
      <textarea rows={2} value={reason} onChange={event => update({ reason: event.target.value })} placeholder={t('product.authoring.verificationReasonPlaceholder')} />
    </label>
    <div className="human-quality-panel__status">
      <span>{t('product.authoring.verifiedDimensions', { count: checked.length, total: requiredQualityDimensions.length })}</span>
      {selfReview && <strong role="alert">{t('product.authoring.independentReviewer')}</strong>}
      {equivalent && <strong>{t('product.authoring.equivalentMustBeGold')}</strong>}
      <Button variant="primary" onClick={approve} disabled={disabled || selfReview || !ready}>{t('product.authoring.approve')}</Button>
    </div>
  </>
}

function AssessmentSummary({ quality }: { quality: CandidateQualityAssessment }) {
  const { locale, t } = useLocale()
  const qualityReasonSummary = useQualityReasonSummary()
  const source = {
    AUTOMATED_STRUCTURAL: t('product.authoring.assessmentRuleBased'),
    LLM_ASSISTED_SEMANTIC: t('product.authoring.assessmentLlmAssisted'),
    HUMAN_VERIFIED: t('product.authoring.assessmentHumanVerified'),
  }[quality.audit_method]
  return <section className="quality-assessment-summary">
    <div><b>{t('product.authoring.latestAssessment')}</b><StatusBadge state={quality.assessment_result} /></div>
    <p>{qualityReasonSummary(quality.overall_reason)}</p>
    <small>{source}</small>
    <details className="quality-technical-details">
      <summary>{t('product.authoring.assessmentTechnicalDetails')}</summary>
      <code>{quality.audit_method} · {quality.assessor_identity}</code>
      {locale === 'zh-CN' && <code>{[
        t('product.authoring.rawReasonDetails'), quality.overall_reason,
        ...quality.findings.map(finding => `${finding.dimension}: ${finding.reason}`),
        ...quality.alternative_candidates.map(item => `${item.alternative_id}: ${item.rationale}`),
      ].join('\n')}</code>}
    </details>
  </section>
}

function useQualityReasonSummary() {
  const { locale, t } = useLocale()
  return (reason: string): string => {
    if (locale !== 'zh-CN') return reason
    if (reason === 'semantic quality requires independent human verification') return t('product.authoring.reasonSemanticVerification')
    if (reason === 'deterministic structure is necessary but semantic admission remains human-owned') return t('product.authoring.reasonHumanOwned')
    if (reason === 'no alternative evidence was found; this does not prove completeness') return t('product.authoring.reasonNoAlternativeNotProof')
    if (reason === 'answer/evidence maps to Bundle 2.0') return t('product.authoring.reasonBundleRepresentable')
    if (reason === 'answer/evidence cannot be faithfully exported') return t('product.authoring.reasonBundleNotRepresentable')
    if (reason === 'no exact or normalized duplicate; SEMANTIC_DUPLICATE requires intent + expected answer + evidence capability review') return t('product.authoring.reasonNoDeterministicDuplicate')
    const alternatives = reason.match(/^(\d+) alternative evidence candidate\(s\) require review$/)
    if (alternatives) return t('product.authoring.reasonAlternativeReview', { count: alternatives[1] })
    const structuralGates = reason.match(/^candidate failed structural gates:\s*(.+)$/)
    if (structuralGates) return t('product.authoring.reasonStructuralGates', { gates: structuralGates[1] })
    const discoveryMethods = reason.match(/^candidate discovered from\s+(.+)$/)
    if (discoveryMethods) return t('product.authoring.reasonAlternativeDiscovered', { methods: discoveryMethods[1] })
    return t('product.authoring.reasonSeeTechnicalDetails')
  }
}
