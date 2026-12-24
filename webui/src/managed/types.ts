import type { AnswerSupportVerdict, ReviewUnavailableReason, RunReviewSummary } from '../types'

export type Session = { subject_id: string; role: 'researcher' | 'custodian' | 'approver' }
export type Page<T> = { items: T[]; next_cursor?: string | null }
export type Job = { job_id: string; run_id: string; status: string; reason_code?: string | null; completed: number; total: number }
export type Study = { study_id: string; owned: boolean }
export type Target = { kind: 'run' | 'study'; id: string }
export const startConflicts = [
  'PROTOCOL_DRIFT', 'INVALID_ANALYSIS', 'INFERENCE_PLAN_REQUIRED', 'INVALID_INFERENCE_PLAN',
  'INVALID_DOMAIN_RULE', 'INFERENCE_FAMILY_MISMATCH', 'INVALID_PRIMARY_SCOPE', 'INVALID_ARM',
  'ARM_BINDING_DRIFT', 'CONFIG_DRIFT', 'INCOMPLETE_MATRIX', 'REPORT_CAPACITY_EXCEEDED',
  'INVALID_REPORT_IDENTIFIER', 'UNVERIFIED_DOMAIN', 'DEPENDENT_DOMAINS', 'UNSUPPORTED_REGISTRATION',
] as const
export type StudyApproval = {
  approval_status: 'UNREGISTERED' | 'PENDING' | 'REJECTED' | 'APPROVED' | 'REVOKED' | 'EXPIRED' | 'UNAVAILABLE'
  can_start: boolean
  start_before?: string
  start_conflict?: typeof startConflicts[number]
}
export type Snapshot = {
  schema_version: 1
  run_id?: string
  completed: number
  total: number
  status: string
  cursor: string
  transition?: string
  case_id?: string
  repetition?: number
} & (
  | { visibility: 'DEV'; study_id?: never; subscription_allowed?: never }
  | StudyApproval & { visibility: 'SEALED_PROGRESS_ONLY' | 'DISCLOSED'; study_id: string; subscription_allowed: boolean }
)
export type StudySnapshot = Extract<Snapshot, { study_id: string }>
export type Disclosure = { disclosure_id: string; report_digest: string; expires_at: string; scope: 'DISCLOSED' }
export type Coordinate = { run_id: string; domain: string; arm_code: string; case_id: string; repetition: number }
export type Pin = { study_id: string; registration_id: string; report_digest: string; visibility: 'DISCLOSED' }
export type Stage = 'candidate' | 'ranked' | 'context'
export type Location = {
  body_ordinal?: number; paragraph_index?: number; table_index?: number; row_index?: number
  column_index?: number; text_start?: number; text_end?: number
}
type Position = { rank: number; locations: Location[] }
export type CaseDetail = Pin & Coordinate & {
  question: string | null
  answer: string | null
  verdict: string
  evidence_result?: 'complete' | 'partial' | 'missing' | 'unlocalized' | 'no_trace' | 'execution_failed'
  answer_support?: {
    verdict: AnswerSupportVerdict | null; source: 'human' | 'llm' | null
    revision: number; unavailable_reason: ReviewUnavailableReason | null
  }
  evidence: (Position & { snippet: string })[]
  stages?: {
    stage: Stage; observation_status: string; completeness: string; item_count: number | null; positions: Position[]
  }[]
  comparison?: {
    status: string; shared_index_verified: boolean
    stages: { stage: Stage; status: string; first_difference: number | null }[]
  } | null
}
type Counts = {
  arm_code: string; answerable: number; judged: number; correct: number; pass_rate: number | null
  unanswerable: number; correct_refusals: number
}
export type Arm = Counts & {
  answer_support?: Pick<RunReviewSummary['answer_support'], 'counts' | 'coverage'>
  primary?: boolean; adapter_id?: string; config_digest?: string | null; worker_identity_digest?: string | null
  queries?: number; failed?: number; needs_review?: number; unavailable?: number
  query_tokens?: number | null; tokens_per_query?: number | null
  evidence_observed?: number
  evidence_coverage?: number | null // Frozen managed-report/2 observation rate only.
  evidence_observation_rate?: number | null; evidence_complete_rate?: number | null
  evidence_complete?: number; evidence_partial?: number; evidence_missing?: number; evidence_unavailable?: number
  evidence_unavailable_reasons?: { execution_failed?: number; no_trace?: number; unlocalized?: number }
}
type Pairs = { planned?: number; questions?: number; paired: number; missing: number; delta: number | null }
export type Domain = Pairs & {
  domain: string; documents: number; wins: number; losses: number; ties: number; arms: Arm[]
  primary_documents?: number; refusal_only_documents?: number
  document_results?: (Pairs & { member_id: string; arms: (Counts & { run_id: string })[] })[]
  inference?: {
    status: string; effect: string; complete_documents: number; minimum_documents: number | null
    minimum_gain: number | null; minimum_evidence_observation_rate?: number | null; evidence_coverage?: number | null
    lower: number | null; upper: number | null; p_value: number | null; adjusted_p_value: number | null; reasons: string[]
  }
  attribution?: {
    scope: string; paired: number; upstream_differences: number; unavailable: number
    unverified_control: number; less_context_loss: number; more_context_loss: number
    stages: { stage: Stage; matched: number; different: number; unavailable: number; comparable: number }[]
  }
}
export type Report = Pin & {
  classification: string
  version?: 'managed-report/2' | 'managed-report/3' | 'managed-report/4'
  protocol_version?: string
  metering_complete?: boolean
  comparison_eligible?: boolean
  inference?: {
    data_kind: string; method: string | null; primary_test: string | null; correction: string | null; interval: string | null
    family_size: number; confidence_level: number | null; seed: number | null; resamples: number | null; effect: string
  }
  domains: Domain[]
  case_index: Coordinate[]
}
export type Review = {
  registration_id: string; registered_by: string; decision: string; reports_available: boolean
}
export type StudyPlan = {
  study_id: string; design_classification?: string; classification?: string
  run_count?: number; queries: number; prepare_upper_bound: number
  arms: Record<string, string>; analysis: Record<string, unknown>; execution_policy?: Record<string, unknown>
  budgets?: { suite_id: string; batches_remaining: number }[]
  protocol?: unknown; comparison?: unknown
}
export type Preview = StudyPlan & StudyApproval & { preview_digest: string }
export type Registration = StudyPlan & {
  registration_id: string; registration_digest: string; decision: string; domains: string[]
  exception_reason?: string; exception_digest?: string; reference_registration_id?: string
}
export type Version = { report_digest: string; classification: string; frozen_at: string }
export type Audit = {
  audit_id: number; actor_id: string; action: string; decision: string; reason_code: string
  resource_id: string | null; occurred_at: string; facts_digest: string | null
}
