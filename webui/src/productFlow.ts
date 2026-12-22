import type {
  AlternativeEvidenceCandidate,
  AlternativeEvidenceReview,
  AuthoringQualityJob,
  AuthoringResolution,
  AuthoringTarget,
  EvaluationDraft,
  FormalDatasetReleaseSummary,
  HumanQualityDecision,
  LLMProviderConfig,
  ProductSystemSummary,
  QualityDimension,
  SystemProfile,
} from './types'
import type { MessageKey } from './i18n'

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

function versionParts(value: string): Array<number | string> {
  return value.replace(/^v/i, '').split(/[.+-]/).map((part) => /^\d+$/.test(part) ? Number(part) : part.toLocaleLowerCase())
}

export function compareProfileVersions(left: string, right: string): number {
  const a = versionParts(left)
  const b = versionParts(right)
  for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
    const av = a[index] ?? 0
    const bv = b[index] ?? 0
    if (av === bv) continue
    if (typeof av === 'number' && typeof bv === 'number') return av - bv
    if (typeof av === 'number') return 1
    if (typeof bv === 'number') return -1
    return av.localeCompare(bv)
  }
  return 0
}

/** Prefer the exact version already configured; otherwise choose the newest registered profile. */
export function defaultSystemProfileKey(profiles: SystemProfile[], systems: ProductSystemSummary[]): string {
  const configured = [...systems].sort((left, right) => right.updated_at.localeCompare(left.updated_at))
  for (const system of configured) {
    const exact = profiles.find((profile) => profile.profile_id === system.profile_id && profile.profile_version === system.profile_version)
    if (exact) return `${exact.profile_id}@${exact.profile_version}`
  }
  const latest = [...profiles].sort((left, right) => compareProfileVersions(right.profile_version, left.profile_version))[0]
  return latest ? `${latest.profile_id}@${latest.profile_version}` : ''
}

export const productSystemCredentialEnvironmentKeys = [
  'LLM_BINDING_API_KEY',
  'QUERY_LLM_BINDING_API_KEY',
  'EMBEDDING_BINDING_API_KEY',
] as const

export type ProductSystemCredentialPurpose = 'service_access' | 'generation' | 'query_generation' | 'embedding' | 'other'

/** Convert server-owned environment identifiers into safe, user-facing purposes. */
export function productSystemCredentialPurpose(environmentKey: string): ProductSystemCredentialPurpose {
  if (environmentKey === 'LLM_BINDING_API_KEY') return 'generation'
  if (environmentKey === 'QUERY_LLM_BINDING_API_KEY') return 'query_generation'
  if (environmentKey === 'EMBEDDING_BINDING_API_KEY') return 'embedding'
  if (environmentKey.endsWith('_API_KEY')) return 'service_access'
  return 'other'
}

export type EvaluationModelUse = 'chat' | 'embedding'
export type EvaluationModelChoice = {
  value: string
  label: string
  provider_id: string
  provider_kind: LLMProviderConfig['kind']
  endpoint: string
  model: string
}

export function evaluationModelChoices(providers: LLMProviderConfig[], use: EvaluationModelUse): EvaluationModelChoice[] {
  const seen = new Set<string>()
  return providers.flatMap((provider) => {
    if (!provider.enabled || provider.health_status !== 'healthy') return []
    const models = use === 'embedding' ? provider.available_embedding_models : provider.available_chat_models
    return models.flatMap((model) => {
      const identity = `${provider.provider_id}\u001f${model}`
      if (!model.trim() || seen.has(identity)) return []
      seen.add(identity)
      return [{
        value: identity,
        label: `${provider.display_name} · ${model}`,
        provider_id: provider.provider_id,
        provider_kind: provider.kind,
        endpoint: provider.endpoint,
        model,
      }]
    })
  })
}

export function productSystemUnavailabilityMessageKey(system: ProductSystemSummary): MessageKey | null {
  if (system.readiness_current) return null
  return system.profile_available
    ? 'product.wizard.systemNeedsCheck'
    : 'product.wizard.systemProfileUnavailable'
}

export type ProductSystemCheckId = 'worker' | 'generation_model' | 'embedding_model'
export type ProductSystemCheckStatus = 'not_tested' | 'passed' | 'failed'

/**
 * Localize stable direct-mode capability statements without hiding an
 * arbitrary failure detail returned by the Worker or external service.
 */
export function productSystemCheckMessageKey(
  connectionMode: ProductSystemSummary['connection_mode'],
  checkId: ProductSystemCheckId,
  status: ProductSystemCheckStatus,
): MessageKey | null {
  if (connectionMode !== 'direct_service' || status !== 'passed') return null
  if (checkId === 'worker') return 'product.systems.directBridgeReady'
  if (checkId === 'generation_model') return 'product.systems.directServiceHealthPassed'
  return 'product.systems.directProvenanceUnavailable'
}

export function isEvaluationDraftRestorable(
  draft: EvaluationDraft,
  releases: FormalDatasetReleaseSummary[],
  systems: ProductSystemSummary[],
  generationChoices: EvaluationModelChoice[],
  embeddingChoices: EvaluationModelChoice[],
): boolean {
  const release = releases.find((candidate) => candidate.release_id === draft.dataset_release_id)
  const readySystem = systems.find((candidate) => (
    candidate.system_id === draft.system_id
    && candidate.profile_id === draft.profile_id
    && candidate.profile_version === draft.profile_version
    && candidate.readiness_current
  ))
  if (readySystem?.connection_mode === 'direct_service') {
    return Boolean(release?.runnable && !draft.runtime_model_selection)
  }
  const generation = draft.runtime_model_selection?.generation
  const embedding = draft.runtime_model_selection?.embedding
  if (!generation || !embedding) return false
  const generationValue = `${generation.provider_id}\u001f${generation.model}`
  const embeddingValue = `${embedding.provider_id}\u001f${embedding.model}`
  return Boolean(
    release?.runnable
    && readySystem
    && generationChoices.some((choice) => choice.value === generationValue)
    && embeddingChoices.some((choice) => choice.value === embeddingValue)
  )
}

export function qualityJobProgress(job: AuthoringQualityJob | null) {
  if (!job) return { completed: 0, failed: 0, total: 0 }
  const completed = job.items.filter((item) => ['succeeded', 'failed', 'cancelled'].includes(item.state)).length
  const failed = job.items.filter((item) => item.state === 'failed').length
  return { completed, failed, total: job.items.length }
}
