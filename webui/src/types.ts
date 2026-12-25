export type AnswerJudgment = 'correct' | 'incorrect' | 'needs_review' | 'unavailable'
export type EvidenceJudgment = 'grounded' | 'missing' | 'ungrounded' | 'unverifiable' | 'needs_review' | 'unavailable'

export interface CaseReviewDecision {
  revision: number
  verdict: AnswerJudgment
  source: 'human' | 'llm'
  reviewer: string
  note: string
  created_at: string
  model: string | null
  prompt_digest: string | null
}

export interface CaseReview {
  run_id: string
  case_id: string
  repetition: number
  artifact_case_digest: string
  latest: CaseReviewDecision | null
  history: CaseReviewDecision[]
}

export type AnswerSupportVerdict = 'supported' | 'unsupported' | 'needs_review'

export interface AnswerSupportReviewDecision {
  revision: number
  verdict: AnswerSupportVerdict
  source: 'human' | 'llm'
  reviewer: string
  note: string
  created_at: string
  model: string | null
  prompt_digest: string | null
}

export interface AnswerSupportReview {
  run_id: string
  case_id: string
  repetition: number
  artifact_case_digest: string
  latest: AnswerSupportReviewDecision | null
  history: AnswerSupportReviewDecision[]
}

export interface ReviewProgress {
  run_id: string
  revision: string
}

export interface SemanticReviewBatchStatus {
  batch_id: number | null
  schema_version: number
  run_id: string
  state: 'not_started' | 'not_configured' | 'queued' | 'running' | 'cancelling' | 'cancelled' | 'completed' | 'completed_with_errors' | 'skipped'
  cancel_requested: boolean
  candidate_count: number
  processed_count: number
  adjudicated_count: number
  needs_human_count: number
  error_count: number
  detail: string | null
  started_at: string | null
  completed_at: string | null
}

export type ReviewUnavailableReason =
  | 'answer_unavailable'
  | 'context_unobserved'
  | 'context_incomplete'
  | 'context_empty'
  | 'context_content_missing'

export interface ReviewOutcome {
  unavailable_reason: ReviewUnavailableReason | null
  reviewable: boolean
  semantic_reviewable: boolean
  effective_verdict: string
  effective_source: 'human' | 'llm' | 'rule' | 'none'
  review_revision: number | null
}

export interface CaseReviewOverlay {
  schema_version: 'case-review-overlay/3'
  run_id: string
  case_id: string
  repetition: number
  artifact_case_digest: string
  answer_correctness: ReviewOutcome & {
    rule_judgment: ArtifactJudgmentV2
    review: CaseReview
    batch_status: SemanticReviewBatchStatus
  }
  answer_support: ReviewOutcome & {
    review: AnswerSupportReview
    batch_status: SemanticReviewBatchStatus
  }
}

export interface RunReviewSummaryCase extends ReviewOutcome {
  case_id: string
  repetition: number
  artifact_case_digest: string
}

export interface RunReviewSummary {
  schema_version: 'run-review-summary/3'
  run_id: string
  raw_artifact_metrics_immutable: true
  correctness: {
    counts: Record<string, number>
    cases: RunReviewSummaryCase[]
    batch_status: SemanticReviewBatchStatus
  }
  answer_support: {
    coverage: {
      eligible: number
      judged: number
      supported_rate: number | null
      unavailable_reasons: Partial<Record<ReviewUnavailableReason, number>>
    }
    counts: Record<string, number>
    cases: RunReviewSummaryCase[]
    batch_status: SemanticReviewBatchStatus
  }
}

export interface RunRecordViewV2 {
  schema_version: '2.0'
  run_id: string
  experiment_id: string
  state: 'pending' | 'running' | 'completed' | 'failed' | 'cancelled'
  resolved_plan_path: string
  resolved_plan_digest: string
  benchmark_release_id: string
  adapter_id: string
  system_id: string
  worker_profile_id: string
  worker_profile_version: string
  created_at: string
  started_at: string | null
  completed_at: string | null
  execution_error: string | null
  artifact_path: 'artifact-v2/artifact.json' | null
  artifact_digest: string | null
  display_name: string
  display_name_source: 'override' | 'generated'
}

export interface FormalDatasetReleaseSummary {
  release_id: string
  dataset_id: string
  name: string
  version: string
  release_digest: string
  parent_release_id: string | null
  case_count: number
  gold_count: number
  canonical_digest: string
  validation_report_digest: string
  runnable: boolean
  runtime_reason: string | null
}

export interface FormalDatasetsResponse {
  releases: FormalDatasetReleaseSummary[]
}

export interface FormalCanonicalObjectView {
  object_id: string
  document_id: string
  object_type: string
  representation_status: string
  document_order: number
  canonical_value: string | null
  provenance: {
    source_sha256: string
    parser_identity: string
    canonicalizer_identity: string
    configuration_digest: string
    extraction_method: string
    source_spans: Array<Record<string, unknown>>
    derived_from_object_ids: string[]
  }
  attributes: Record<string, unknown>
}

export interface FormalEvidenceView {
  evidence_id: string
  canonical_object_id: string
  role: string
  rationale: string | null
  reachable: boolean
  canonical: FormalCanonicalObjectView | null
}

export interface FormalMsesPathView {
  path_id: string
  clauses: Array<{ clause_id: string; alternatives: string[] }>
}

export interface FormalGoldContent {
  gold_id: string
  gold_revision_id: string
  revision: number
  lifecycle: string
  answer: {
    kind: string
    canonical: string | string[] | null
    accepted_values: string[]
    locale: string | null
    unit: string | null
    tolerance: string | null
  }
  evidence: FormalEvidenceView[]
  mses_paths: FormalMsesPathView[]
  dependencies: Array<{ dependency_id: string; depends_on: string[]; description: string }>
  negative_scope_object_ids: string[]
  negative_rationale: string | null
  origin: Record<string, unknown>
  actor: string
  reason: string
  lineage: {
    reviews: Array<Record<string, unknown>>
    approvals: Array<Record<string, unknown>>
    adjudications: Array<Record<string, unknown>>
  }
}

export interface FormalCaseContent {
  case_id: string
  case_revision_id: string
  revision: number
  lifecycle: string
  question: string
  language: string
  target_id: string
  source_object_ids: string[]
  source_digest: string
  canonical_contract_digest: string | null
  origin: Record<string, unknown>
  actor: string
  reason: string
  gold: FormalGoldContent
  relation_context: Array<{
    relation_id: string
    relation_type: string
    source_object_id: string
    target_object_id: string
    attributes: Record<string, unknown>
  }>
  lineage: {
    reviews: Array<Record<string, unknown>>
    approvals: Array<Record<string, unknown>>
    adjudications: Array<Record<string, unknown>>
  }
}

export interface FormalReleaseContentResponse {
  release: {
    release_id: string
    dataset_id: string
    version: string
    release_digest: string
    parent_release_id: string | null
    canonical_digest: string
    source_digest: string
    validation_report_digest: string
    case_count: number
    gold_count: number
    canonical_schema_version: string
  }
  cases: FormalCaseContent[]
}

export interface FormalCaseListItem {
  case_id: string
  question: string
  language: string
  lifecycle: string
}

export interface FormalReleaseCaseIndexResponse {
  release: FormalReleaseContentResponse['release']
  cases: FormalCaseListItem[]
}

export interface FormalDocumentCell {
  text: string
  row: number
  column: number
  row_span: number
  column_span: number
  object_ids: string[]
}

export interface FormalDocumentBlock {
  block_id: string
  kind: string
  text: string
  document_order: number
  object_ids: string[]
  cells: FormalDocumentCell[]
  heading_level: number | null
  page_break_before: boolean
  list_level: number | null
}

export interface FormalDocumentView {
  document_id: string
  filename: string
  blocks: FormalDocumentBlock[]
}

export interface SystemProfile {
  profile_id: string
  profile_version: string
  display_name: string
  system_id: string
  adapter_id: string
  default_logical_endpoint: string
  docker_available: boolean
  managed_credential_keys: string[]
  model_binding: 'independent' | 'shared_ollama' | 'worker_managed'
  query_modes: string[]
  query_timeout_min_seconds: number | null
  direct_service_supported?: boolean
  direct_service_credential_key?: string | null
  is_latest: boolean
}

export type ArtifactViewAvailability = 'available' | 'corrupted'
export type ObservationStatus = 'observed' | 'unsupported' | 'unobserved' | 'failed' | 'corrupted'
export type ObservationCompleteness = 'complete' | 'truncated' | 'partial' | 'unknown'
export type ArtifactMetricStatus = 'observed' | 'unavailable'

export interface ArtifactVerification {
  valid: boolean
  missing: string[]
  unexpected: string[]
  mismatched: string[]
  invalid_models?: string[]
}

export interface MetricDescriptorV2 {
  metric_id: string
  scorer_id: string
  scorer_version: string
  scorer_digest: string
  aggregation: string
  stage: 'candidate' | 'ranked' | 'context' | null
  cutoff: number | null
  candidate_cutoff: number
  ranked_cutoff: number
  context_budget: number
}

export interface MetricDescriptorBindingV2 {
  metric_id: string
  descriptor_digest: string
  descriptor: MetricDescriptorV2
}

export interface AggregateMetricV2 {
  metric_id: string
  status: ArtifactMetricStatus
  value: number | null
  case_count: number
  observed_case_count: number
  unavailable_case_count: number
  descriptor_digests: string[]
  reason: string | null
}

export interface EvaluationMetricV2 {
  metric_id: string
  status: ArtifactMetricStatus
  value: number | null
  lower_bound: number
  upper_bound: number
  descriptor: MetricDescriptorV2
  reason: string | null
}

export interface ArtifactJudgmentV2 {
  status: 'observed' | 'needs_review' | 'unavailable'
  value: string | null
  reason: string | null
}

export interface ArtifactEvidenceJudgmentV2 {
  status: 'observed' | 'unavailable'
  value: 'complete' | 'partial' | 'missing' | null
  reason: string | null
}

export interface ObservedStageItemV2 {
  native_chunk_id: string
  native_rank: number
  runtime_score: number | null
  content_sha256: string
  content: string | null
  provenance_edge_ids: string[]
  /** Compact receipt-backed links retained by the presentation projection. */
  presentation_source_object_ids?: string[]
  metadata: Record<string, unknown>
}

export interface StageObservationV2 {
  stage: 'candidate' | 'ranked' | 'context'
  observation_status: ObservationStatus
  completeness: ObservationCompleteness
  configured_cutoff: number | null
  proven_prefix_depth: number | null
  items: ObservedStageItemV2[]
  reason: string | null
  diagnostics: Record<string, unknown>
}

export interface ContentObservationV2 {
  observation_status: ObservationStatus
  completeness: ObservationCompleteness
  content: string | null
  content_sha256: string | null
  reason: string | null
}

export interface RunArtifactCaseV2 {
  schema_version: '2.0'
  case_digest: string
  case_id: string
  repetition: number
  seed: number
  status: string
  benchmark_case: {
    case_id: string
    case_revision_id: string
    target_id: string
    question: string
    language: string
    source_object_ids: string[]
    gold: {
      gold_id: string
      gold_revision_id: string
      case_id: string
      case_revision_id: string
      source_identity: Record<string, unknown>
      answer: { kind: string; canonical: string | string[] | null; accepted_values: string[]; locale: string | null; unit: string | null; tolerance: string | number | null }
      evidence: Array<{
      evidence_id: string
      document_id: string
        canonical_object_id: string
        role: 'required' | 'supporting' | 'conflicting' | 'near_miss' | 'negative_scope'
        canonical_object_type: string
        canonical_value: string
        canonical_witness_sha256: string
      }>
      mses_paths: Array<{ path_id: string; clauses: Array<{ clause_id: string; alternatives: string[] }> }>
      dependencies: Array<Record<string, unknown>>
      negative_scope_object_ids: string[]
      negative_rationale: string | null
    }
  }
  trace_validation: { status: ObservationStatus; reason: string | null }
  adapter_result: {
    protocol_version: '2.0'
    adapter_id: string
    adapter_version: string
    system_id: string
    system_version: string
    trace: {
      runtime_profile: { profile_id: string; system_id: string; system_version: string; configuration_digest: string }
      observation_profile: { profile_id: string; adapter_id: string; adapter_version: string; profile_digest: string }
      ingestion_catalog: { observation_status: ObservationStatus; completeness: ObservationCompleteness; items: unknown[]; reason: string | null }
      raw_retrieval: StageObservationV2
      ranked_retrieval: StageObservationV2
      final_context: StageObservationV2
      prompt_trace: ContentObservationV2
      answer: ContentObservationV2
      transformations: unknown[]
      mapping_diagnostics: unknown[]
      presentation_proof_counts?: {
        ingestion_catalog_items: number
        canonical_mapping_records: number
        mapping_diagnostics: number
        provenance_edges: number
        transformations: number
        validation_receipts: number
      }
      trace_digest: string
    }
  } | null
  evaluation: {
    scorer_id: string
    scorer_version: string
    scorer_digest: string
    trace_digest: string | null
    gold_revision_id: string
    metrics: EvaluationMetricV2[]
    localizations: Array<Record<string, unknown>>
    pipeline_deltas: Array<Record<string, unknown>>
    failure: { kind: string; cutoff: number | null; reason: string; proof_subjects: string[] } | null
  }
  answer_judgment: ArtifactJudgmentV2
  evidence_judgment: ArtifactEvidenceJudgmentV2
  error: { code: string; message: string; retryable: boolean } | null
}

export interface ArtifactOverviewV2 {
  schema_version: '2.0'
  run_id: string
  artifact_contract_version: '2.0'
  availability: ArtifactViewAvailability
  reason: string | null
  verification: ArtifactVerification
  manifest: {
    benchmark_identity: { release_id: string; release_digest: string; benchmark_snapshot_digest: string; source_identity: Record<string, unknown> }
    runtime_profiles: Array<{ profile_id: string; system_id: string; system_version: string; configuration_digest: string }>
    observation_profiles: Array<{ profile_id: string; adapter_id: string; adapter_version: string; profile_digest: string }>
    artifact_digest: string
  } | null
  summary: {
    case_count: number
    execution_status_counts: Record<string, number>
    metrics: AggregateMetricV2[]
    leaderboard_eligibility: {
      eligible: boolean
      case_count: number
      required_metric_ids: string[]
      descriptor_digests: Record<string, string>
      reasons: string[]
    }
  } | null
  metric_descriptors: MetricDescriptorBindingV2[]
}

export interface RunCaseIndexEntryV2 {
  case_id: string
  repetition: number
  seed: number
  status: string
  question: string
  answer_judgment: ArtifactJudgmentV2
  evidence_judgment: ArtifactEvidenceJudgmentV2
  core_metrics_available: boolean
  failure_kind: string | null
}

export interface ArtifactCaseIndexViewV2 {
  schema_version: '2.0'
  run_id: string
  artifact_contract_version: '2.0'
  availability: ArtifactViewAvailability
  reason: string | null
  verification: ArtifactVerification
  cases: RunCaseIndexEntryV2[]
}

export interface ArtifactCaseViewV2 {
  schema_version: '2.0'
  run_id: string
  artifact_contract_version: '2.0'
  availability: ArtifactViewAvailability
  reason: string | null
  verification: ArtifactVerification
  artifact_case: RunArtifactCaseV2 | null
}

export interface ProductSystemSummary {
  connection_id?: string | null
  system_id: string
  display_name: string
  profile_id: string
  profile_version: string
  execution_provider: 'local' | 'docker'
  connection_mode?: 'managed_worker' | 'direct_service'
  service_url?: string | null
  provenance_capability?: 'canonical' | 'answer_only'
  logical_endpoint_ref: string
  configuration_digest: string
  secret_keys: string[]
  configured: boolean
  profile_available: boolean
  connection_test_status: 'not_tested' | 'passed' | 'failed'
  last_connection_tested_at: string | null
  connection_test_config_digest: string | null
  worker_test_status: 'not_tested' | 'passed' | 'failed'
  generation_model_test_status: 'not_tested' | 'passed' | 'failed'
  embedding_model_test_status: 'not_tested' | 'passed' | 'failed'
  connection_test_messages: Partial<Record<'worker' | 'generation_model' | 'embedding_model', string>>
  readiness_current: boolean
  updated_at: string
}

export type LLMProviderKind = 'ollama' | 'openai_compatible'
export type LLMHealthStatus = 'not_checked' | 'healthy' | 'unreachable' | 'model_unavailable' | 'invalid'
export type LLMLatencyStatus = 'not_checked' | 'measured' | 'unreachable' | 'invalid'
export type LLMStage = 'target_discovery' | 'question_generation' | 'answer_evidence' | 'review_assist' | 'calibration' | 'runtime_generation' | 'runtime_embedding'

export interface LLMProviderConfig {
  provider_id: string
  display_name: string
  kind: LLMProviderKind
  review_transport: 'local' | 'remote' | 'unavailable'
  endpoint: string
  model: string
  embedding_model: string | null
  enabled: boolean
  api_key_configured: boolean
  health_status: LLMHealthStatus
  available_models: string[]
  available_chat_models: string[]
  available_embedding_models: string[]
  health_message: string | null
  last_checked_at: string | null
  latency_status: LLMLatencyStatus
  latency_ms: number | null
  last_latency_checked_at: string | null
}

export interface LLMStageBinding {
  stage: LLMStage
  provider_id: string
  model: string | null
  enabled: boolean
  fallback_provider_id: string | null
}

export interface LLMConfigRevision {
  schema_version: string
  revision_id: string
  config_version: number
  created_at: string
  actor: string
  reason: string
  parent_revision_id: string | null
  config_digest: string
  providers: LLMProviderConfig[]
  bindings: LLMStageBinding[]
}

export interface SystemConnectionPayload {
  connection_id?: string | null
  system_id: string
  display_name: string
  profile_id: string
  profile_version: string
  execution_provider: 'local' | 'docker'
  connection_mode?: 'managed_worker' | 'direct_service'
  service_url?: string | null
  logical_endpoint_ref: string
  python_executable?: string
  non_secret_environment?: Record<string, string>
  secret_bindings?: Record<string, string>
  adapter_overrides?: Record<string, unknown>
  query_overrides?: Record<string, unknown>
  metric_overrides?: Record<string, unknown>
  request_timeout_seconds?: number
}

export interface AuthoringDataset {
  authoring_dataset_id: string
  state: string
  created_at: string
  updated_at: string
  archived_at?: string | null
  source: { original_filename: string; sha256: string; size_bytes: number }
  document_id: string | null
  canonical_digest: string | null
  canonical_contract_digest?: string | null
  analysis: { record_count?: number; records_by_status?: Record<string, number>; records_by_object_type?: Record<string, number> }
  failure: string | null
  formal_release_ids?: string[]
}

export interface AuthoringTarget {
  target_id: string
  capability: string
  source_object_ids: string[]
  primary_object_ids: string[]
  context_object_ids: string[]
  retrieval_route: string[]
  distractor_object_ids: string[]
  confidence: number
  discovery_method: string
  flags: string[]
  rationale: string
  target_revision_digest: string | null
  assessment_result: AssessmentResult | null
  admission_state: AdmissionState
  generation_eligible: boolean
  migration_required?: boolean
  admission_assessments: TargetAdmissionAssessment[]
  revision_family_id?: string | null
  revision_number?: number
  parent_target_id?: string | null
  superseded_by_target_id?: string | null
  revision_reason?: string | null
  revision_author?: string | null
  revised_at?: string | null
}

export interface AuthoringTargetRevisionResponse {
  superseded: AuthoringTarget
  successor: AuthoringTarget
}

export interface PublicationMember {
  case_id: string
  candidate_id: string
  question: string
  target_id: string
  eligible: boolean
  reason: 'superseded' | 'missing_target' | 'not_admitted' | null
  successor_target_id: string | null
  replacement_case_ids: string[]
}

export interface PublicationPlan {
  selection_digest: string
  members: PublicationMember[]
  eligible_case_ids: string[]
}

export interface PublicationRequest {
  display_name: string
  release_version: string
  actor: string
  case_ids: string[]
  selection_digest: string
}

export interface PublishedAuthoringRelease {
  release_id: string
  dataset_id: string
  name: string | null
  version: string
  case_ids: string[]
  case_count: number
  gold_count: number
}

export type AssessmentResult = 'PASS' | 'WARN' | 'FAIL' | 'REVIEW'
export type AssessmentConfidence = 'HIGH' | 'MEDIUM' | 'LOW'
export type AdmissionState = 'PENDING' | 'ADMITTED' | 'REJECTED'
export type AuditMethod = 'AUTOMATED_STRUCTURAL' | 'LLM_ASSISTED_SEMANTIC' | 'HUMAN_VERIFIED'
export type GoldCompletenessStatus = 'CONFIRMED_INCOMPLETE' | 'LIKELY_INCOMPLETE' | 'NO_ALTERNATIVE_FOUND' | 'HUMAN_REVIEW_REQUIRED'

export interface TargetAdmissionAssessment {
  assessment_id: string
  target_revision_digest: string
  assessment_result: AssessmentResult
  reason_codes: string[]
  reason: string
  confidence: AssessmentConfidence
  needs_human_review: boolean
  audit_method: AuditMethod
  policy_version: string
  assessor_identity: string
  created_at: string
}

export interface AuthoringTargetPreviewItem {
  object_type: string
  text: string
  table: {
    row: number | null
    column: number | null
    header_path: string[]
  } | null
}

export interface AuthoringTargetPreview {
  target_id: string
  source: AuthoringTargetPreviewItem[]
  context: AuthoringTargetPreviewItem[]
  distractors: AuthoringTargetPreviewItem[]
}

export interface AuthoringEvidence {
  source_object_id: string
  required_group?: string
  near_miss_object_ids?: string[]
}

export interface AuthoringResolution {
  answer_kind: 'text' | 'numeric' | 'formula' | 'set' | 'abstain'
  canonical_answer?: string | string[] | null
  accepted_values?: string[]
  locale?: string | null
  unit?: string | null
  tolerance?: number | null
  evidence?: AuthoringEvidence[]
  dependency_graph?: Array<Record<string, unknown>>
  negative_scope_object_ids?: string[]
  negative_rationale?: string | null
  resolution_method?: string
  provider_metadata?: Record<string, unknown>
}

export type QualityDimension =
  | 'question_naturalness'
  | 'question_ambiguity_scope'
  | 'question_evidence_dependency'
  | 'capability_question_type'
  | 'answer_correctness'
  | 'answer_granularity'
  | 'evidence_support'
  | 'evidence_granularity'
  | 'gold_completeness'
  | 'evidence_logic_representability'
  | 'duplicate_status'

export interface QualityFinding {
  dimension: QualityDimension
  judgment: AssessmentResult
  reason: string
  confidence: AssessmentConfidence
  needs_human_review: boolean
  audit_method: AuditMethod
}

export interface AlternativeEvidenceCandidate {
  alternative_id: string
  canonical_object_id: string
  discovery_methods: string[]
  score: number
  rationale: string
  exact_normalized_witness: boolean
}

export interface AlternativeEvidenceReview {
  alternative_id: string
  decision: 'equivalent' | 'not_equivalent' | 'supporting_only'
  reason: string
}

export interface HumanQualityDecision {
  findings: QualityFinding[]
  gold_completeness: GoldCompletenessStatus
  alternative_reviews: AlternativeEvidenceReview[]
  evidence_complete: boolean
  completeness_reason: string
  overall_reason: string
}

export interface CandidateQualityAssessment {
  quality_schema_version: '1.0' | '1.1'
  assessment_id: string
  candidate_id: string
  candidate_version: number
  binding: {
    case_revision_id: string
    gold_revision_id: string
    question_revision_digest: string
    answer_revision_digest: string
    gold_semantics_digest: string
    target_revision_digest: string
    canonical_document_digest: string
    policy_version: string
    input_digest: string
  }
  question_type: string
  assessment_result: AssessmentResult
  overall_reason: string
  confidence: AssessmentConfidence
  needs_human_review: boolean
  findings: QualityFinding[]
  gold_completeness: GoldCompletenessStatus
  alternative_candidates: AlternativeEvidenceCandidate[]
  alternative_reviews: AlternativeEvidenceReview[]
  evidence_complete: boolean | null
  completeness_reason: string | null
  audit_method: AuditMethod
  assessor_identity: string
  created_at: string
  stale: boolean
}

export interface AuthoringCandidate {
  candidate_id: string
  target_id: string
  version: number
  state: string
  question: string
  language: string
  source_object_ids: string[]
  generation_method: string
  answer_evidence: AuthoringResolution | null
  gates: Array<{ gate_id: string; status: 'PASS' | 'FLAG' | 'FAIL'; message: string; details?: Record<string, unknown> }>
}

export type AuthoringGenerationJobState = 'queued' | 'running' | 'completed' | 'partial' | 'failed' | 'cancelled'
export type AuthoringGenerationItemState = 'pending' | 'running' | 'succeeded' | 'failed' | 'cancelled'

export interface AuthoringGenerationJobItem {
  target_id: string
  state: AuthoringGenerationItemState
  attempts: number
  candidate_id: string | null
  error_code: string | null
  error_detail: string | null
  started_at: string | null
  completed_at: string | null
}

export interface AuthoringGenerationJob {
  job_id: string
  authoring_dataset_id: string
  provider: string
  seed: number
  remote_consent: boolean
  state: AuthoringGenerationJobState
  items: AuthoringGenerationJobItem[]
  requested_at: string
  started_at: string | null
  completed_at: string | null
  cancel_requested: boolean
}

export type AuthoringAnalysisJobState = 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'

export interface AuthoringAnalysisJob {
  job_id: string
  authoring_dataset_id: string
  state: AuthoringAnalysisJobState
  phase: string
  phase_detail: string
  phase_updated_at?: string | null
  attempts?: number
  elapsed_seconds?: number
  processed_records?: number
  total_records?: number | null
  progress_percent?: number | null
  requested_at: string
  started_at: string | null
  completed_at: string | null
  cancel_requested: boolean
  error_code: string | null
  error_detail: string | null
}

export interface AuthoringTargetReassessment {
  summary: {
    target_count: number
    migrated_count: number
    reassessed_count: number
    admitted_count: number
    pending_count: number
    rejected_count: number
  }
  targets: AuthoringTarget[]
}

export interface AuthoringQualityJobItem {
  candidate_id: string
  state: AuthoringGenerationItemState
  attempts: number
  assessment_id: string | null
  error_code: string | null
  error_detail: string | null
  started_at: string | null
  completed_at: string | null
}

export interface AuthoringQualityJob {
  job_id: string
  authoring_dataset_id: string
  provider: string
  seed: number
  remote_consent: boolean
  state: AuthoringGenerationJobState
  items: AuthoringQualityJobItem[]
  requested_at: string
  started_at: string | null
  completed_at: string | null
  cancel_requested: boolean
}

export type AuthoringDiscoveryJobState = 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
export type AuthoringDiscoveryJobPhase = 'queued' | 'building_rule_targets' | 'awaiting_model' | 'saving_results' | 'completed' | 'failed'

export interface AuthoringDiscoveryJob {
  job_id: string
  authoring_dataset_id: string
  provider: string
  seed: number
  remote_consent: boolean
  state: AuthoringDiscoveryJobState
  phase: AuthoringDiscoveryJobPhase
  phase_detail: string
  requested_at: string
  started_at: string | null
  completed_at: string | null
  cancel_requested: boolean
  total_source_records: number
  model_source_records: number
  rule_target_count: number
  target_count: number
  error_code: string | null
  error_detail: string | null
}

interface EvaluationSettings {
  connection_id?: string | null
  mode: 'basic' | 'advanced'
  dataset_release_id: string
  system_id: string
  profile_id: string
  profile_version: string
  display_name: string
  adapter_overrides: Record<string, unknown>
  query_overrides: Record<string, unknown>
  metric_overrides: Record<string, unknown>
  case_ids: string[] | null
  seed: number
  repetitions: number
}

export interface EvaluationDraftRequest extends EvaluationSettings {
  draft_id?: string
  generation_provider_id?: string
  generation_model?: string
  embedding_provider_id?: string
  embedding_model?: string
}

export interface EvaluationDraft extends EvaluationSettings {
  draft_id: string
  draft_digest: string
  finalized: boolean
  created_at: string
  updated_at: string
  runtime_model_selection: {
    generation: { provider_id: string; provider_kind: LLMProviderKind; logical_endpoint_ref: string; model: string; provider_config_digest: string; api_key_configured: boolean }
    embedding: { provider_id: string; provider_kind: LLMProviderKind; logical_endpoint_ref: string; model: string; provider_config_digest: string; api_key_configured: boolean }
  } | null
}

export interface EvaluationPreview {
  experiment: ExperimentSpec
  draft_digest: string
  preview_digest: string
  remote_confirmation_required: boolean
  finalized: boolean
  queue_requested: boolean | null
  job: JobRecord | null
}

export interface ProductSystemDraftTestResult {
  status: 'not_tested' | 'passed' | 'failed'
  config_digest: string
  effective_endpoint_identity_digest: string
  tested_at: string
  worker: { status: 'not_tested' | 'passed' | 'failed'; message: string | null }
  model: { status: 'not_tested' | 'passed' | 'failed'; message: string | null }
  embedding: { status: 'not_tested' | 'passed' | 'failed'; message: string | null }
  system_id: string
  adapter_id: string
  execution_provider: 'local' | 'docker'
  checks: Array<{ check_id: 'worker' | 'generation_model' | 'embedding_model'; status: 'not_tested' | 'passed' | 'failed'; detail: string | null }>
  detail: string | null
}

export interface SystemSummary {
  system_id: string
  adapter_id: string
  adapter_factory: string
  python_executable: string
  environment_keys: string[]
  request_timeout_seconds: number
  description: string
}

export interface ExperimentSpec {
  runtime_model_selection?: EvaluationDraft['runtime_model_selection']
  connection_id?: string | null
  experiment_id: string
  display_name?: string | null
  dataset_release_id: string
  system_id: string
  adapter_id: string
  adapter_config: Record<string, unknown>
  query_config: Record<string, unknown>
  metric_config: Record<string, unknown>
  case_ids: string[] | null
  case_selection_id: string
  seed: number
  repetitions: number
}

export interface JobRecord {
  job_id: string
  status: string
  resolved_plan_path: string
  resolved_plan_digest: string
  run_id: string | null
  error: string | null
  updated_at: string
  experiment: ExperimentSpec
}

export interface ComparisonResponse {
  tier: 'task_comparable' | 'strict_controlled' | 'exploratory'
  compatible: boolean
  reasons: string[]
  may_declare_winner: boolean
  metric_decisions: Array<{
    metric_id: string
    comparable: boolean
    reasons: string[]
    coverage_by_run: Record<string, number>
    winner_eligible: boolean
  }>
  runs: Array<{ run: RunRecordViewV2; summary: ArtifactOverviewV2 }>
}
