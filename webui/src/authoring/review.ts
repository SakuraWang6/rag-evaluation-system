import type {
  AlternativeEvidenceCandidate,
  AlternativeEvidenceReview,
  AuthoringCandidate,
  AuthoringDataset,
  AuthoringQualityJob,
  AuthoringResolution,
  AuthoringTarget,
  CandidateQualityAssessment,
  HumanQualityDecision,
  QualityDimension,
} from '../types'
import type { MessageKey } from '../i18n'

const authoringTargetRationaleKeys: Record<string, MessageKey> = {
  'deterministic body-block discovery': 'product.authoring.rationale.bodyBlock',
  'deterministic table data-cell discovery with visible header context': 'product.authoring.rationale.tableCell',
  'repeated entity/value across sections': 'product.authoring.rationale.crossSection',
  'plausible near-miss negative from sibling table cells': 'product.authoring.rationale.nearMissNegative',
  'rich-object diagnostic discovery': 'product.authoring.rationale.richObject',
  'manual reviewer target': 'product.authoring.rationale.manual',
  'model proposal': 'product.authoring.rationale.modelProposal',
}

const authoringAdmissionReasonKeys: Record<string, MessageKey> = {
  primary_object_missing: 'product.authoring.admissionCode.primaryObjectMissing',
  primary_representation_not_supported: 'product.authoring.admissionCode.primaryRepresentationUnsupported',
  primary_gold_ineligible: 'product.authoring.admissionCode.primaryGoldIneligible',
  primary_value_empty: 'product.authoring.admissionCode.primaryValueEmpty',
  primary_placeholder: 'product.authoring.admissionCode.primaryPlaceholder',
  primary_self_reference_label: 'product.authoring.admissionCode.primarySelfReference',
  primary_structural_block: 'product.authoring.admissionCode.primaryStructuralBlock',
  context_representation_unverified: 'product.authoring.admissionCode.contextUnverified',
  table_primary_not_single_data_cell: 'product.authoring.admissionCode.tablePrimaryNotSingleCell',
  table_header_as_primary: 'product.authoring.admissionCode.tableHeaderPrimary',
  table_row_label_as_primary: 'product.authoring.admissionCode.tableRowLabelPrimary',
  table_context_insufficient: 'product.authoring.admissionCode.tableContextInsufficient',
  semantic_relation_requires_human: 'product.authoring.admissionCode.semanticHumanReview',
  rich_object_requires_human: 'product.authoring.admissionCode.richObjectHumanReview',
  capability_not_structurally_proven: 'product.authoring.admissionCode.capabilityUnproven',
  standalone_text_too_short: 'product.authoring.admissionCode.standaloneTextShort',
  version_authority_relation_unproven: 'product.authoring.admissionCode.versionAuthorityUnproven',
  terminal_target_correction_requires_human_review: 'product.authoring.admissionCode.terminalCorrectionReview',
}

/** Translate server-owned deterministic labels without rewriting arbitrary reviewer/model prose. */
export function authoringTargetRationaleMessageKey(rationale: string): MessageKey | null {
  const exact = authoringTargetRationaleKeys[rationale]
  if (exact) return exact
  if (rationale.startsWith('candidate discovered from ')) return 'product.authoring.rationale.rediscovered'
  return null
}

export function authoringAdmissionReasonMessageKey(reasonCode: string): MessageKey | null {
  return authoringAdmissionReasonKeys[reasonCode] ?? null
}

export const requiredQualityDimensions: QualityDimension[] = [
  'question_naturalness',
  'question_ambiguity_scope',
  'question_evidence_dependency',
  'capability_question_type',
  'answer_correctness',
  'answer_granularity',
  'evidence_support',
  'evidence_granularity',
  'gold_completeness',
  'evidence_logic_representability',
  'duplicate_status',
]

/** Generation is fail-closed: legacy/pending/rejected targets never enter a request. */
export function generationEligibleTargets(targets: AuthoringTarget[]): AuthoringTarget[] {
  return targets.filter((target) => target.generation_eligible === true && target.admission_state === 'ADMITTED')
}

export function matchingAuthoringTargets(targets: AuthoringTarget[], query: string): AuthoringTarget[] {
  const needle = query.normalize('NFKC').trim().toLocaleLowerCase()
  return needle
    ? targets.filter((target) => [target.capability, target.rationale, target.target_id, ...target.primary_object_ids]
      .some((value) => value.normalize('NFKC').toLocaleLowerCase().includes(needle)))
    : targets
}

export function visibleTargetWindow(targets: AuthoringTarget[], query: string, limit = 80, offset = 0): AuthoringTarget[] {
  const matches = matchingAuthoringTargets(targets, query)
  const start = Math.max(0, offset)
  return matches.slice(start, start + Math.max(1, limit))
}

/** Render canonical answers in an editor without collapsing a set into prose. */
export function canonicalAnswerEditorText(resolution: AuthoringResolution | null | undefined): string {
  const value = resolution?.canonical_answer
  if (value === undefined || value === null) return ''
  return Array.isArray(value) ? value.join('\n') : value
}

/** Parse the one-value-per-line set editor and tolerate the legacy middle-dot display. */
export function parseSetCanonicalAnswer(value: string): string[] {
  return [...new Set(value.split(/\r?\n|·/u).map((item) => item.trim()).filter(Boolean))]
}

/** Keep the canonical value's runtime shape aligned with the selected answer kind. */
export function resolutionForAnswerKind(
  resolution: AuthoringResolution,
  answerKind: AuthoringResolution['answer_kind'],
): AuthoringResolution {
  const editorValue = canonicalAnswerEditorText(resolution)
  if (answerKind === 'abstain') {
    return { ...resolution, answer_kind: answerKind, canonical_answer: null, accepted_values: [], tolerance: null }
  }
  if (answerKind === 'set') {
    return { ...resolution, answer_kind: answerKind, canonical_answer: parseSetCanonicalAnswer(editorValue), tolerance: null }
  }
  const canonical = Array.isArray(resolution.canonical_answer)
    ? resolution.canonical_answer.map((item) => item.trim()).filter(Boolean).join('；')
    : editorValue
  return {
    ...resolution,
    answer_kind: answerKind,
    canonical_answer: canonical,
    tolerance: answerKind === 'numeric' ? resolution.tolerance : null,
  }
}

/** Apply text-editor input using the canonical shape required by its kind. */
export function resolutionWithEditedCanonical(
  resolution: AuthoringResolution,
  editorValue: string,
): AuthoringResolution {
  if (resolution.answer_kind === 'abstain') return { ...resolution, canonical_answer: null }
  if (resolution.answer_kind === 'set') {
    return { ...resolution, canonical_answer: parseSetCanonicalAnswer(editorValue) }
  }
  return { ...resolution, canonical_answer: editorValue.trim() }
}

/** Keep actions bound to a target that is actually visible in the current window. */
export function selectedTargetInWindow(targets: AuthoringTarget[], selectedId: string): AuthoringTarget | null {
  return targets.find((target) => target.target_id === selectedId) ?? targets[0] ?? null
}

export type AlternativeReviewDraft = Record<string, Pick<AlternativeEvidenceReview, 'decision' | 'reason'>>

export function currentQualityAssessment(
  assessments: CandidateQualityAssessment[],
  candidate: AuthoringCandidate,
  dataset: AuthoringDataset | null,
  target: AuthoringTarget | undefined,
): CandidateQualityAssessment | null {
  if (!dataset || !target?.generation_eligible || target.superseded_by_target_id) return null
  const documentDigest = dataset.canonical_contract_digest ?? dataset.canonical_digest
  return assessments.filter(({ binding, audit_method, candidate_id, candidate_version, stale }) =>
    stale === false && candidate_id === candidate.candidate_id && candidate_version === candidate.version &&
    (audit_method === 'AUTOMATED_STRUCTURAL' || audit_method === 'LLM_ASSISTED_SEMANTIC') &&
    binding?.case_revision_id && binding.gold_revision_id && binding.policy_version &&
    binding.target_revision_digest === target.target_revision_digest &&
    binding.canonical_document_digest === documentDigest &&
    [binding.question_revision_digest, binding.answer_revision_digest, binding.gold_semantics_digest,
      binding.input_digest, binding.target_revision_digest, binding.canonical_document_digest]
      .every(digest => /^[0-9a-f]{64}$/.test(digest))
  ).sort((left, right) => right.created_at.localeCompare(left.created_at))[0] ?? null
}

export function buildHumanVerifiedDecision(
  reason: string,
  alternatives: AlternativeEvidenceCandidate[],
  reviews: AlternativeReviewDraft,
  verifiedDimensions: readonly QualityDimension[],
): HumanQualityDecision {
  const normalizedReason = reason.trim()
  if (!normalizedReason) throw new Error('human quality verification requires a reason')
  const verified = new Set(verifiedDimensions)
  const missingDimensions = requiredQualityDimensions.filter((dimension) => !verified.has(dimension))
  if (missingDimensions.length) throw new Error(`human verification is incomplete: ${missingDimensions.join(', ')}`)
  const alternativeReviews = alternatives.map((alternative) => {
    const review = reviews[alternative.alternative_id]
    if (!review || !['equivalent', 'not_equivalent', 'supporting_only'].includes(review.decision)) {
      throw new Error(`alternative ${alternative.alternative_id} requires an explicit decision`)
    }
    if (!review?.reason.trim()) throw new Error(`alternative ${alternative.alternative_id} requires a review reason`)
    return {
      alternative_id: alternative.alternative_id,
      decision: review.decision,
      reason: review.reason.trim(),
    }
  })
  if (alternativeReviews.some((review) => review.decision === 'equivalent')) {
    throw new Error('equivalent omitted evidence must be added to Gold before approval')
  }
  return {
    findings: requiredQualityDimensions.map((dimension) => ({
      dimension,
      judgment: 'PASS',
      reason: normalizedReason,
      confidence: 'HIGH',
      needs_human_review: false,
      audit_method: 'HUMAN_VERIFIED',
    })),
    gold_completeness: 'NO_ALTERNATIVE_FOUND',
    alternative_reviews: alternativeReviews,
    evidence_complete: true,
    completeness_reason: normalizedReason,
    overall_reason: normalizedReason,
  }
}

export function qualityJobProgress(job: AuthoringQualityJob | null) {
  if (!job) return { completed: 0, failed: 0, total: 0 }
  const completed = job.items.filter((item) => ['succeeded', 'failed', 'cancelled'].includes(item.state)).length
  const failed = job.items.filter((item) => item.state === 'failed').length
  return { completed, failed, total: job.items.length }
}
