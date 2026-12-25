import type {
  ArtifactCaseIndexViewV2,
  ArtifactCaseViewV2,
  ArtifactOverviewV2,
  ComparisonResponse,
  FormalCaseContent,
  FormalReleaseCaseIndexResponse,
  FormalReleaseContentResponse,
  FormalDatasetsResponse,
  FormalDocumentView,
  ExperimentSpec,
  JobRecord,
  RunRecordViewV2,
  ReviewProgress,
  RunReviewSummary,
  SystemSummary,
  SystemProfile,
  ProductSystemSummary,
  SystemConnectionPayload,
  EvaluationDraft,
  EvaluationDraftRequest,
  EvaluationPreview,
  AuthoringDataset,
  AuthoringAnalysisJob,
  AuthoringTarget,
  AuthoringTargetRevisionResponse,
  AuthoringTargetReassessment,
  AuthoringTargetPreview,
  AuthoringCandidate,
  AuthoringDiscoveryJob,
  AuthoringGenerationJob,
  AuthoringQualityJob,
  PublicationPlan,
  PublicationRequest,
  PublishedAuthoringRelease,
  CandidateQualityAssessment,
  HumanQualityDecision,
  AuthoringResolution,
  LLMConfigRevision,
  LLMProviderConfig,
  LLMStageBinding,
  ProductSystemDraftTestResult,
} from './types'

const API_ROOT = (import.meta.env.VITE_RAG_EVAL_API || 'http://127.0.0.1:8765/api/v1').replace(/\/$/, '')

export type HistoryPage<T> = { items: T[]; next_cursor: string | null }

function historyPage<T>(path: string, cursor?: string) {
  return request<HistoryPage<T>>(cursor ? path + '?cursor=' + encodeURIComponent(cursor) : path)
}

export class ApiRequestError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message)
    this.name = 'ApiRequestError'
  }
}

// HTTP header values are Latin-1 only.  File names selected from a Chinese
// desktop therefore need an ASCII transport form; the API restores UTF-8
// before storing the original source name.
const uploadFilenameHeader = (filename: string) => `utf-8''${encodeURIComponent(filename)}`

async function requestResponse(path: string, init?: RequestInit): Promise<Response> {
  let response: Response
  try {
    response = await fetch(`${API_ROOT}${path}`, {
      ...init,
      headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    })
  } catch (cause) {
    const message = cause instanceof Error ? cause.message : String(cause)
    throw new Error(`${message} (${API_ROOT}${path})`)
  }
  if (!response.ok) {
    const body = await response.text()
    let message = body || `${response.status} ${response.statusText}`
    try {
      const parsed = JSON.parse(body) as { detail?: unknown }
      if (typeof parsed.detail === 'string') message = parsed.detail
    } catch {
      // Preserve non-JSON server details verbatim.
    }
    throw new ApiRequestError(response.status, message)
  }
  return response
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await requestResponse(path, init)
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

export const api = {
  health: () => request<{ status: string; schema_version: number; producer: string; product_layer_enabled?: boolean }>('/health'),
  formalDatasets: () => request<FormalDatasetsResponse>('/product/formal-datasets'),
  formalDatasetContent: (releaseId: string) => request<FormalReleaseContentResponse>(`/product/formal-datasets/${encodeURIComponent(releaseId)}/content`),
  formalDatasetCaseIndex: (releaseId: string) => request<FormalReleaseCaseIndexResponse>(`/product/formal-datasets/${encodeURIComponent(releaseId)}/cases`),
  formalDatasetCase: (releaseId: string, caseId: string) => request<FormalCaseContent>(`/product/formal-datasets/${encodeURIComponent(releaseId)}/cases/${encodeURIComponent(caseId)}`),
  formalDatasetDocument: (releaseId: string) => request<FormalDocumentView>(`/product/formal-datasets/${encodeURIComponent(releaseId)}/document`),
  formalDatasetSourceUrl: (releaseId: string) => `${API_ROOT}/product/formal-datasets/${encodeURIComponent(releaseId)}/source`,
  formalDatasetNativeDocumentUrl: (releaseId: string) => `${API_ROOT}/product/formal-datasets/${encodeURIComponent(releaseId)}/document/native`,
  deleteFormalDataset: (releaseId: string) => request<{ release_id: string; deleted: boolean }>(`/product/formal-datasets/${encodeURIComponent(releaseId)}`, { method: 'DELETE' }),
  systems: () => request<SystemSummary[]>('/systems'),
  experiments: () => request<ExperimentSpec[]>('/experiments'),
  jobs: (cursor?: string) => historyPage<JobRecord>('/jobs', cursor),
  activeJobs: () => request<JobRecord[]>('/jobs/active'),
  job: (jobId: string) => request<JobRecord>(`/jobs/${encodeURIComponent(jobId)}`),
  cancelJob: (jobId: string) => request<JobRecord>(`/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
  runs: (cursor?: string) => historyPage<RunRecordViewV2>('/runs', cursor),
  run: (runId: string) => request<RunRecordViewV2>(`/runs/${encodeURIComponent(runId)}`),
  summary: (runId: string) => request<ArtifactOverviewV2>(`/runs/${encodeURIComponent(runId)}/summary`),
  reviewProgress: (runId: string, signal?: AbortSignal) => request<ReviewProgress>(`/runs/${encodeURIComponent(runId)}/reviews/progress`, { signal }),
  runReviewSummary: (runId: string, signal?: AbortSignal) => request<RunReviewSummary>(`/runs/${encodeURIComponent(runId)}/reviews/summary`, { signal }),
  cases: (runId: string) => request<{ cases: ArtifactCaseViewV2[] }>(`/runs/${encodeURIComponent(runId)}/cases`),
  caseIndex: (runId: string) => request<ArtifactCaseIndexViewV2>(`/runs/${encodeURIComponent(runId)}/cases/index`),
  case: (runId: string, caseId: string, repetition: number) => request<ArtifactCaseViewV2>(`/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}/presentation?repetition=${encodeURIComponent(repetition)}`),
  caseReviews: (runId: string, caseId: string, repetition: number, signal?: AbortSignal) => request<import('./types').CaseReviewOverlay>(`/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}/reviews?repetition=${encodeURIComponent(repetition)}`, { signal }),
  reviewCase: (runId: string, caseId: string, repetition: number, payload: { verdict: 'correct' | 'incorrect' | 'needs_review'; reviewer: string; note: string }) => request<import('./types').CaseReview>(`/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}/review?repetition=${encodeURIComponent(repetition)}`, { method: 'POST', body: JSON.stringify(payload) }),
  semanticReviewCase: (runId: string, caseId: string, repetition: number, remoteConsent = false) => request<import('./types').CaseReview>(`/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}/semantic-review?repetition=${encodeURIComponent(repetition)}`, { method: 'POST', body: JSON.stringify({ remote_consent: remoteConsent }) }),
  reviewAnswerSupport: (runId: string, caseId: string, repetition: number, payload: { verdict: 'supported' | 'unsupported' | 'needs_review'; reviewer: string; note: string }) => request<import('./types').AnswerSupportReview>(`/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}/answer-support-review?repetition=${encodeURIComponent(repetition)}`, { method: 'POST', body: JSON.stringify(payload) }),
  semanticReviewAnswerSupport: (runId: string, caseId: string, repetition: number, remoteConsent = false) => request<import('./types').AnswerSupportReview>(`/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}/semantic-answer-support-review?repetition=${encodeURIComponent(repetition)}`, { method: 'POST', body: JSON.stringify({ remote_consent: remoteConsent }) }),
  cancelSemanticReview: (runId: string, axis: 'answer-correctness' | 'answer-support', batchId: number) =>
    request<import('./types').SemanticReviewBatchStatus>(`/runs/${encodeURIComponent(runId)}/semantic-reviews/${axis}/cancel?batch_id=${batchId}`, { method: 'POST' }),
  startSemanticReviewBatch: async (runId: string, axis: 'answer-correctness' | 'answer-support', retryOf?: number) => {
    const retry = retryOf === undefined ? '' : `?retry_of=${retryOf}`
    const response = await requestResponse(`/runs/${encodeURIComponent(runId)}/semantic-reviews/${axis}${retry}`, { method: 'POST' })
    return { accepted: response.status === 202, status: await response.json() as import('./types').SemanticReviewBatchStatus }
  },
  renameRun: (runId: string, payload: { display_name: string; actor?: string; note?: string }) => request<{ run: RunRecordViewV2; presentation: { history: Array<Record<string, unknown>> } }>(`/runs/${encodeURIComponent(runId)}/presentation`, { method: 'PUT', body: JSON.stringify(payload) }),
  verify: (runId: string) => request<{ valid: boolean; missing: string[]; unexpected: string[]; mismatched: string[]; invalid_models: string[] }>(`/runs/${encodeURIComponent(runId)}/artifacts/verify`),
  compare: (runIds: string[], tier: string) => request<ComparisonResponse>('/comparisons/validate', {
    method: 'POST', body: JSON.stringify({ run_ids: runIds, tier }),
  }),
  productStatus: () => request<{ enabled: boolean }>('/product/status'),
  llmConfig: () => request<LLMConfigRevision>('/product/llm/config'),
  saveLlmConfig: (payload: { base_revision_id: string; providers: Array<Pick<LLMProviderConfig, 'provider_id' | 'display_name' | 'kind' | 'endpoint' | 'model' | 'embedding_model' | 'enabled'>>; bindings: LLMStageBinding[]; actor: string; reason: string; secrets?: Record<string, string> }) => request<LLMConfigRevision>('/product/llm/config', {
    method: 'PUT', body: JSON.stringify(payload),
  }),
  testLlmProvider: (providerId: string) => request<LLMProviderConfig>(`/product/llm/providers/${encodeURIComponent(providerId)}/health`, { method: 'POST' }),
  measureLlmProviderLatency: (providerId: string) => request<LLMProviderConfig>(`/product/llm/providers/${encodeURIComponent(providerId)}/speed`, { method: 'POST' }),
  profiles: () => request<SystemProfile[]>('/product/profiles'),
  productSystems: () => request<ProductSystemSummary[]>('/product/systems'),
  saveProductSystem: (connection: SystemConnectionPayload, secrets: Record<string, string> = {}, expectedUpdatedAt: string | null = null) => request<ProductSystemSummary>('/product/systems', {
    method: 'POST', body: JSON.stringify({ connection, secrets, expected_updated_at: expectedUpdatedAt }),
  }),
  testProductSystemDraft: (connection: SystemConnectionPayload, secrets: Record<string, string> = {}) => request<ProductSystemDraftTestResult>('/product/systems/test-draft', {
    method: 'POST', body: JSON.stringify({ connection, secrets }),
  }),
  deleteProductSystem: (systemId: string, expectedUpdatedAt: string) => request<{ system_id: string; deleted: boolean; previous_execution_provider: string; secret_keys: string[] }>(`/product/systems/${encodeURIComponent(systemId)}?expected_updated_at=${encodeURIComponent(expectedUpdatedAt)}`, { method: 'DELETE' }),
  removeProductSystemSecret: (systemId: string, environmentKey: string, expectedUpdatedAt: string) => request<ProductSystemSummary>(`/product/systems/${encodeURIComponent(systemId)}/secrets/${encodeURIComponent(environmentKey)}?expected_updated_at=${encodeURIComponent(expectedUpdatedAt)}`, { method: 'DELETE' }),
  testProductSystem: (systemId: string) => request<ProductSystemDraftTestResult>(`/product/systems/${encodeURIComponent(systemId)}/test`, { method: 'POST' }),
  authoringDatasets: () => request<AuthoringDataset[]>('/authoring/datasets'),
  authoringDataset: (datasetId: string) => request<AuthoringDataset>(`/authoring/datasets/${encodeURIComponent(datasetId)}`),
  uploadAuthoringDocument: async (file: File) => {
    let response: Response
    try {
      response = await fetch(`${API_ROOT}/authoring/datasets`, { method: 'POST', headers: { 'Content-Type': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'X-RAG-EVAL-Filename': uploadFilenameHeader(file.name) }, body: file })
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : String(cause)
      throw new Error(`${message} (${API_ROOT}/authoring/datasets)`)
    }
    if (!response.ok) throw new Error(await response.text())
    return response.json() as Promise<AuthoringDataset>
  },
  analyzeAuthoringDocument: (datasetId: string) => request<AuthoringDataset>(`/authoring/datasets/${encodeURIComponent(datasetId)}/analyze`, { method: 'POST' }),
  authoringAnalysisJobs: (datasetId: string) => request<AuthoringAnalysisJob[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/analysis-jobs`),
  createAuthoringAnalysisJob: (datasetId: string) => request<AuthoringAnalysisJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/analysis-jobs`, { method: 'POST', body: JSON.stringify({}) }),
  cancelAuthoringAnalysisJob: (datasetId: string, jobId: string) => request<AuthoringAnalysisJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/analysis-jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
  retryAuthoringAnalysisJob: (datasetId: string, jobId: string) => request<AuthoringAnalysisJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/analysis-jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST', body: JSON.stringify({}) }),
  authoringSourceUrl: (datasetId: string) => `${API_ROOT}/authoring/datasets/${encodeURIComponent(datasetId)}/source`,
  authoringDocument: (datasetId: string) => request<FormalDocumentView>(`/authoring/datasets/${encodeURIComponent(datasetId)}/document`),
  authoringNativeDocumentUrl: (datasetId: string) => `${API_ROOT}/authoring/datasets/${encodeURIComponent(datasetId)}/document/native`,
  authoringTargets: (datasetId: string) => request<AuthoringTarget[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/targets`),
  authoringTargetPreview: (datasetId: string, targetId: string) => request<AuthoringTargetPreview>(`/authoring/datasets/${encodeURIComponent(datasetId)}/targets/${encodeURIComponent(targetId)}/preview`),
  discoverAuthoringTargets: (datasetId: string, provider: 'rule' | 'ollama' | 'remote' = 'rule', remoteConsent = false) => request<AuthoringTarget[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/targets/discover`, { method: 'POST', body: JSON.stringify({ provider, remote_consent: remoteConsent }) }),
  authoringDiscoveryJobs: (datasetId: string) => request<AuthoringDiscoveryJob[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/discovery-jobs`),
  createAuthoringDiscoveryJob: (datasetId: string, provider: 'rule' | 'ollama' | 'remote' = 'rule', remoteConsent = false) => request<AuthoringDiscoveryJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/discovery-jobs`, { method: 'POST', body: JSON.stringify({ provider, remote_consent: remoteConsent }) }),
  cancelAuthoringDiscoveryJob: (datasetId: string, jobId: string) => request<AuthoringDiscoveryJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/discovery-jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
  retryAuthoringDiscoveryJob: (datasetId: string, jobId: string, remoteConsent = false) => request<AuthoringDiscoveryJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/discovery-jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST', body: JSON.stringify({ remote_consent: remoteConsent }) }),
  reviewAuthoringTargetAdmission: (datasetId: string, targetId: string, decision: 'PASS' | 'FAIL', reviewer: string, reason: string) => request<AuthoringTarget>(`/authoring/datasets/${encodeURIComponent(datasetId)}/targets/${encodeURIComponent(targetId)}/admission-reviews`, { method: 'POST', body: JSON.stringify({ decision, reviewer, reason }) }),
  batchAdmitAuthoringTargets: (datasetId: string, targetIds: string[], reviewer: string, reason: string) => request<{ targets: AuthoringTarget[] }>(`/authoring/datasets/${encodeURIComponent(datasetId)}/targets/admission-reviews/batch`, { method: 'POST', body: JSON.stringify({ target_ids: targetIds, reviewer, reason }) }),
  createAuthoringTargetRevision: (datasetId: string, targetId: string, reviewer: string, reason: string) => request<AuthoringTargetRevisionResponse>(`/authoring/datasets/${encodeURIComponent(datasetId)}/targets/${encodeURIComponent(targetId)}/revisions`, { method: 'POST', body: JSON.stringify({ reviewer, reason }) }),
  reassessAuthoringTargets: (datasetId: string) => request<AuthoringTargetReassessment>(`/authoring/datasets/${encodeURIComponent(datasetId)}/targets/reassess`, { method: 'POST', body: JSON.stringify({}) }),
  authoringCandidates: (datasetId: string) => request<AuthoringCandidate[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates`),
  authoringQualityJobAssessments: (datasetId: string, jobId: string) => request<CandidateQualityAssessment[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/quality-jobs/${encodeURIComponent(jobId)}/assessments`),
  authoringCandidateQualityAssessments: (datasetId: string, candidateId: string) => request<CandidateQualityAssessment[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates/${encodeURIComponent(candidateId)}/quality-assessments`),
  refreshAuthoringCandidateStructuralQualityAssessment: (datasetId: string, candidateId: string) => request<CandidateQualityAssessment>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates/${encodeURIComponent(candidateId)}/quality-assessments/structural`, { method: 'POST' }),
  authoringQualityJobs: (datasetId: string) => request<AuthoringQualityJob[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/quality-jobs`),
  createAuthoringQualityJob: (datasetId: string, candidateIds: string[], provider: 'ollama' | 'remote' = 'ollama', remoteConsent = false) => request<AuthoringQualityJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/quality-jobs`, { method: 'POST', body: JSON.stringify({ candidate_ids: candidateIds, provider, remote_consent: remoteConsent }) }),
  cancelAuthoringQualityJob: (datasetId: string, jobId: string) => request<AuthoringQualityJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/quality-jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
  retryAuthoringQualityJob: (datasetId: string, jobId: string, candidateIds?: string[], remoteConsent = false) => request<AuthoringQualityJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/quality-jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST', body: JSON.stringify({ ...(candidateIds?.length ? { candidate_ids: candidateIds } : {}), remote_consent: remoteConsent }) }),
  createAuthoringQuestion: (datasetId: string, targetId: string, question: string, editor: string) => request<AuthoringCandidate>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates`, { method: 'POST', body: JSON.stringify({ target_id: targetId, question, editor }) }),
  generateAuthoringProposal: (datasetId: string, targetId: string, provider: 'ollama' | 'remote' = 'ollama', remoteConsent = false) => request<AuthoringCandidate>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates/generate-proposal`, { method: 'POST', body: JSON.stringify({ target_id: targetId, provider, remote_consent: remoteConsent }) }),
  authoringGenerationJobs: (datasetId: string) => request<AuthoringGenerationJob[]>(`/authoring/datasets/${encodeURIComponent(datasetId)}/generation-jobs`),
  createAuthoringGenerationJob: (datasetId: string, targetIds: string[], provider: 'ollama' | 'remote' = 'ollama', remoteConsent = false) => request<AuthoringGenerationJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/generation-jobs`, { method: 'POST', body: JSON.stringify({ target_ids: targetIds, provider, remote_consent: remoteConsent }) }),
  cancelAuthoringGenerationJob: (datasetId: string, jobId: string) => request<AuthoringGenerationJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/generation-jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
  retryAuthoringGenerationJob: (datasetId: string, jobId: string, targetIds?: string[], remoteConsent = false) => request<AuthoringGenerationJob>(`/authoring/datasets/${encodeURIComponent(datasetId)}/generation-jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST', body: JSON.stringify({ ...(targetIds?.length ? { target_ids: targetIds } : {}), remote_consent: remoteConsent }) }),
  resolveAuthoringCandidate: (datasetId: string, candidateId: string, expectedCandidateVersion: number, resolution: AuthoringResolution, editor: string) => request<AuthoringCandidate>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates/${encodeURIComponent(candidateId)}/resolve`, { method: 'POST', body: JSON.stringify({ expected_candidate_version: expectedCandidateVersion, resolution, editor }) }),
  generateAuthoringAnswer: (datasetId: string, candidateId: string, expectedCandidateVersion: number, provider: 'ollama' | 'remote' = 'ollama', remoteConsent = false) => request<AuthoringCandidate>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates/${encodeURIComponent(candidateId)}/resolve/generate`, { method: 'POST', body: JSON.stringify({ expected_candidate_version: expectedCandidateVersion, provider, remote_consent: remoteConsent }) }),
  reviewAuthoringCandidate: (datasetId: string, candidateId: string, expectedCandidateVersion: number, decision: 'accept' | 'edit' | 'reject', reviewer: string, note = '', editedQuestion?: string, editedResolution?: AuthoringResolution, qualityDecision?: HumanQualityDecision) => request<AuthoringCandidate>(`/authoring/datasets/${encodeURIComponent(datasetId)}/candidates/${encodeURIComponent(candidateId)}/review`, { method: 'POST', body: JSON.stringify({ expected_candidate_version: expectedCandidateVersion, decision, reviewer, note, ...(editedQuestion === undefined ? {} : { edited_question: editedQuestion }), ...(editedResolution === undefined ? {} : { edited_resolution: editedResolution }), ...(qualityDecision === undefined ? {} : { quality_decision: qualityDecision }) }) }),
  authoringPublicationPlan: (datasetId: string) => request<PublicationPlan>(`/authoring/datasets/${encodeURIComponent(datasetId)}/publication-plan`),
  publishAuthoringFormalRelease: (datasetId: string, selection: PublicationRequest) =>
    request<PublishedAuthoringRelease>(`/authoring/datasets/${encodeURIComponent(datasetId)}/formal-releases`, {
      method: 'POST', body: JSON.stringify(selection),
    }),
  archiveAuthoringDataset: (datasetId: string) => request<AuthoringDataset>(`/authoring/datasets/${encodeURIComponent(datasetId)}/archive`, { method: 'POST' }),
  deleteAuthoringDataset: (datasetId: string) => request<void>(`/authoring/datasets/${encodeURIComponent(datasetId)}`, { method: 'DELETE' }),
  evaluationDrafts: () => request<EvaluationDraft[]>('/product/evaluation-drafts'),
  saveEvaluationDraft: (draft: EvaluationDraftRequest) => request<EvaluationDraft>('/product/evaluation-drafts', {
    method: 'POST', body: JSON.stringify(draft),
  }),
  previewEvaluationDraft: (draftId: string) => request<EvaluationPreview>(`/product/evaluation-drafts/${encodeURIComponent(draftId)}/preview`),
  finalizeEvaluationDraft: (draftId: string, previewDigest: string, confirmRemote: boolean) => request<{ experiment: ExperimentSpec; job: JobRecord; replayed: boolean }>(`/product/evaluation-drafts/${encodeURIComponent(draftId)}/finalize`, {
    method: 'POST', body: JSON.stringify({ queue: true, preview_digest: previewDigest, confirm_remote: confirmRemote }),
  }),
}
