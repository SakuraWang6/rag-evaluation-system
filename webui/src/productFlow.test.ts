import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './api'
import {
  detectedProviderModelCounts,
  llmProviderDraftHasChanges,
} from './components/ProductPages'
import {
  buildHumanVerifiedDecision,
  authoringAdmissionReasonMessageKey,
  authoringTargetRationaleMessageKey,
  canonicalAnswerEditorText,
  defaultSystemProfileKey,
  evaluationModelChoices,
  generationEligibleTargets,
  isEvaluationDraftRestorable,
  matchingAuthoringTargets,
  productSystemCheckMessageKey,
  productSystemUnavailabilityMessageKey,
  requiredQualityDimensions,
  resolutionForAnswerKind,
  resolutionWithEditedCanonical,
  selectedTargetInWindow,
  visibleTargetWindow,
} from './productFlow'
import type { AuthoringTarget, EvaluationDraft, FormalDatasetReleaseSummary, LLMProviderConfig, ProductSystemSummary, SystemProfile } from './types'

afterEach(() => vi.unstubAllGlobals())

const target = (id: string, admission: AuthoringTarget['admission_state']): AuthoringTarget => ({
  target_id: id,
  capability: 'single_document_retrieval',
  source_object_ids: ['object-1'],
  primary_object_ids: ['object-1'],
  context_object_ids: [],
  retrieval_route: ['vector'],
  distractor_object_ids: [],
  confidence: 1,
  discovery_method: 'rule',
  flags: [],
  rationale: 'source fact',
  target_revision_digest: 'a'.repeat(64),
  assessment_result: admission === 'ADMITTED' ? 'PASS' : null,
  admission_state: admission,
  generation_eligible: admission === 'ADMITTED',
  admission_assessments: [],
})

const provider = (patch: Partial<LLMProviderConfig>): LLMProviderConfig => ({
  provider_id: 'local-a',
  display_name: 'Local A',
  kind: 'ollama',
  endpoint: 'http://127.0.0.1:11434',
  model: 'same-model',
  embedding_model: 'same-embedding',
  enabled: true,
  api_key_configured: false,
  health_status: 'healthy',
  available_models: ['same-model', 'same-embedding'],
  available_chat_models: ['same-model'],
  available_embedding_models: ['same-embedding'],
  health_message: null,
  last_checked_at: '2026-09-12T00:00:00Z',
  latency_status: 'not_checked',
  latency_ms: null,
  last_latency_checked_at: null,
  ...patch,
})

const productSystem = (patch: Partial<ProductSystemSummary> = {}): ProductSystemSummary => ({
  system_id: 'lightrag',
  display_name: 'LightRAG',
  profile_id: 'lightrag',
  profile_version: '1.0.2',
  execution_provider: 'local',
  logical_endpoint_ref: 'ollama.local',
  configuration_digest: 'sha256:configuration',
  secret_keys: [],
  configured: true,
  profile_available: true,
  connection_test_status: 'passed',
  last_connection_tested_at: '2026-09-12T00:00:00Z',
  connection_test_config_digest: 'sha256:test',
  worker_test_status: 'passed',
  generation_model_test_status: 'passed',
  embedding_model_test_status: 'passed',
  connection_test_messages: {},
  readiness_current: true,
  updated_at: '2026-09-12T00:00:00Z',
  ...patch,
})

describe('authoring safety contracts', () => {
  it('maps deterministic authoring rationale and admission codes to localized copy', () => {
    expect(authoringTargetRationaleMessageKey('repeated entity/value across sections')).toBe('product.authoring.rationale.crossSection')
    expect(authoringTargetRationaleMessageKey('candidate discovered from rule, ollama')).toBe('product.authoring.rationale.rediscovered')
    expect(authoringTargetRationaleMessageKey('reviewer wrote this sentence')).toBeNull()
    expect(authoringAdmissionReasonMessageKey('semantic_relation_requires_human')).toBe('product.authoring.admissionCode.semanticHumanReview')
    expect(authoringAdmissionReasonMessageKey('future_server_code')).toBeNull()
  })

  it('fails closed and submits only explicitly admitted targets', () => {
    expect(generationEligibleTargets([
      target('pending', 'PENDING'),
      target('admitted', 'ADMITTED'),
      target('rejected', 'REJECTED'),
    ]).map((item) => item.target_id)).toEqual(['admitted'])
  })

  it('falls back to the first visible target instead of retaining a filtered-out selection', () => {
    const visible = [target('visible-a', 'ADMITTED'), target('visible-b', 'ADMITTED')]
    expect(selectedTargetInWindow(visible, 'hidden-old')?.target_id).toBe('visible-a')
    expect(selectedTargetInWindow(visible, 'visible-b')?.target_id).toBe('visible-b')
    expect(selectedTargetInWindow([], 'hidden-old')).toBeNull()
  })

  it('keeps every large-workspace target reachable through stable pages', () => {
    const targets = Array.from({ length: 4278 }, (_, index) => target(`target-${String(index).padStart(4, '0')}`, 'ADMITTED'))
    expect(visibleTargetWindow(targets, '', 80, 0)).toHaveLength(80)
    expect(visibleTargetWindow(targets, '', 80, 4240).map((item) => item.target_id)).toEqual(targets.slice(4240).map((item) => item.target_id))
    expect(matchingAuthoringTargets(targets, 'target-4277').map((item) => item.target_id)).toEqual(['target-4277'])
  })

  it('preserves the canonical answer shape when the reviewer changes its kind', () => {
    const text = { answer_kind: 'text' as const, canonical_answer: '甲 · 乙', accepted_values: [] }
    const setAnswer = resolutionForAnswerKind(text, 'set')
    expect(setAnswer.canonical_answer).toEqual(['甲', '乙'])
    expect(canonicalAnswerEditorText(setAnswer)).toBe('甲\n乙')
    expect(resolutionWithEditedCanonical(setAnswer, '甲\n乙\n甲').canonical_answer).toEqual(['甲', '乙'])
    expect(resolutionForAnswerKind(setAnswer, 'numeric').canonical_answer).toBe('甲；乙')
    expect(resolutionForAnswerKind(text, 'abstain').canonical_answer).toBeNull()
  })

  it('builds the exact HUMAN_VERIFIED decision and rejects an omitted equivalent', () => {
    const alternative = {
      alternative_id: 'alternative-1',
      canonical_object_id: 'object-2',
      discovery_methods: ['answer_match'],
      score: 1,
      rationale: 'same value elsewhere',
      exact_normalized_witness: true,
    }
    expect(() => buildHumanVerifiedDecision('Checked exact question, answer and Gold.', [alternative], {
      'alternative-1': { decision: 'not_equivalent', reason: 'Different scope.' },
    }, [])).toThrow(/incomplete/)
    const decision = buildHumanVerifiedDecision('Checked exact question, answer and Gold.', [alternative], {
      'alternative-1': { decision: 'not_equivalent', reason: 'Different scope.' },
    }, requiredQualityDimensions)
    expect(decision.findings).toHaveLength(11)
    expect(decision.findings.every((item) => item.audit_method === 'HUMAN_VERIFIED' && item.judgment === 'PASS')).toBe(true)
    expect(decision.evidence_complete).toBe(true)
    expect(() => buildHumanVerifiedDecision('Checked.', [alternative], {
      'alternative-1': { decision: 'equivalent', reason: 'Also proves the answer.' },
    }, requiredQualityDimensions)).toThrow(/added to Gold/)
  })
})

describe('system and runtime model selection', () => {
  it('treats the untouched provider defaults as pristine and prompts only for real edits', () => {
    const pristine = { display_name: '', kind: 'ollama' as const, endpoint: 'http://127.0.0.1:11434', api_key: '' }
    expect(llmProviderDraftHasChanges(pristine)).toBe(false)
    expect(llmProviderDraftHasChanges({ ...pristine, display_name: 'Local model' })).toBe(true)
    expect(llmProviderDraftHasChanges({ ...pristine, endpoint: 'http://127.0.0.1:22468' })).toBe(true)
    expect(llmProviderDraftHasChanges({ ...pristine, kind: 'openai_compatible', api_key: 'secret' })).toBe(true)
  })

  it('counts detected chat and embedding models without double-counting shared names', () => {
    expect(detectedProviderModelCounts(provider({
      available_models: ['shared', 'chat-only', 'embed-only'],
      available_chat_models: ['shared', 'chat-only'],
      available_embedding_models: ['shared', 'embed-only'],
    }))).toEqual({ total: 3, chat: 2, embedding: 2 })
    expect(detectedProviderModelCounts(provider({
      available_models: ['legacy-a', 'legacy-b'],
      available_chat_models: [],
      available_embedding_models: [],
    }))).toEqual({ total: 2, chat: 2, embedding: 0 })
  })

  it('keeps the exact configured profile, otherwise defaults to the newest version', () => {
    const profiles: SystemProfile[] = [
      { profile_id: 'lightrag', profile_version: '1.0.0', display_name: 'LightRAG', system_id: 'lightrag', adapter_id: 'lightrag', default_logical_endpoint: 'ollama.local', docker_available: true, query_modes: ['naive'], query_timeout_min_seconds: 30 },
      { profile_id: 'lightrag', profile_version: '1.0.2', display_name: 'LightRAG', system_id: 'lightrag', adapter_id: 'lightrag', default_logical_endpoint: 'ollama.local', docker_available: true, query_modes: ['naive'], query_timeout_min_seconds: 30 },
    ]
    expect(defaultSystemProfileKey(profiles, [])).toBe('lightrag@1.0.2')
    const configured: ProductSystemSummary = { system_id: 'lightrag', display_name: 'Existing', profile_id: 'lightrag', profile_version: '1.0.0', execution_provider: 'local', logical_endpoint_ref: 'ollama.local', configuration_digest: 'sha256:configuration', secret_keys: [], configured: true, profile_available: true, connection_test_status: 'not_tested', last_connection_tested_at: null, connection_test_config_digest: null, worker_test_status: 'not_tested', generation_model_test_status: 'not_tested', embedding_model_test_status: 'not_tested', connection_test_messages: {}, readiness_current: false, updated_at: '2026-09-12T00:00:00Z' }
    expect(defaultSystemProfileKey(profiles, [configured])).toBe('lightrag@1.0.0')
  })

  it('keeps unavailable systems visible and restores drafts only against runnable current resources', () => {
    const readySystem = productSystem()
    expect(productSystemUnavailabilityMessageKey(readySystem)).toBeNull()
    expect(productSystemUnavailabilityMessageKey(productSystem({ readiness_current: false }))).toBe('product.wizard.systemNeedsCheck')
    expect(productSystemUnavailabilityMessageKey(productSystem({ profile_available: false, readiness_current: false }))).toBe('product.wizard.systemProfileUnavailable')

    const release: FormalDatasetReleaseSummary = {
      release_id: 'release-a', dataset_id: 'dataset-a', name: 'Dataset A', version: '1.0.0',
      release_digest: 'sha256:release', parent_release_id: null, case_count: 1, gold_count: 1,
      canonical_digest: 'sha256:canonical', validation_report_digest: 'sha256:validation',
      runnable: true, runtime_reason: null,
    }
    const draft: EvaluationDraft = {
      mode: 'basic', dataset_release_id: release.release_id, system_id: readySystem.system_id,
      profile_id: readySystem.profile_id, profile_version: readySystem.profile_version, display_name: '',
      runtime_model_selection: {
        generation: { provider_id: 'local-a', provider_kind: 'ollama', logical_endpoint_ref: 'http://127.0.0.1:11434', model: 'same-model', provider_config_digest: 'sha256:generation', api_key_configured: false },
        embedding: { provider_id: 'local-a', provider_kind: 'ollama', logical_endpoint_ref: 'http://127.0.0.1:11434', model: 'same-embedding', provider_config_digest: 'sha256:embedding', api_key_configured: false },
      },
      adapter_overrides: {}, query_overrides: {}, metric_overrides: {}, case_ids: null, seed: 0, repetitions: 1,
    }
    const generationChoices = evaluationModelChoices([provider({})], 'chat')
    const embeddingChoices = evaluationModelChoices([provider({})], 'embedding')
    expect(isEvaluationDraftRestorable(draft, [release], [readySystem], generationChoices, embeddingChoices)).toBe(true)
    expect(isEvaluationDraftRestorable(draft, [release], [productSystem({ profile_available: false, readiness_current: false })], generationChoices, embeddingChoices)).toBe(false)
    expect(isEvaluationDraftRestorable(draft, [{ ...release, runnable: false }], [readySystem], generationChoices, embeddingChoices)).toBe(false)
    expect(isEvaluationDraftRestorable(draft, [release], [readySystem], [], embeddingChoices)).toBe(false)
    const directSystem = productSystem({
      connection_mode: 'direct_service',
      service_url: 'http://127.0.0.1:49153',
      provenance_capability: 'answer_only',
    })
    const directDraft: EvaluationDraft = {
      ...draft,
      runtime_model_selection: null,
    }
    expect(isEvaluationDraftRestorable(directDraft, [release], [directSystem], [], [])).toBe(true)
    expect(isEvaluationDraftRestorable(draft, [release], [directSystem], generationChoices, embeddingChoices)).toBe(false)
  })

  it('localizes stable direct-mode readiness statements but preserves failure diagnostics', () => {
    expect(productSystemCheckMessageKey('direct_service', 'worker', 'passed')).toBe('product.systems.directBridgeReady')
    expect(productSystemCheckMessageKey('direct_service', 'generation_model', 'passed')).toBe('product.systems.directServiceHealthPassed')
    expect(productSystemCheckMessageKey('direct_service', 'embedding_model', 'passed')).toBe('product.systems.directProvenanceUnavailable')
    expect(productSystemCheckMessageKey('direct_service', 'generation_model', 'failed')).toBeNull()
    expect(productSystemCheckMessageKey('managed_worker', 'generation_model', 'passed')).toBeNull()
  })

  it('excludes unchecked/disabled providers and retains provider identity for same-named models', () => {
    const choices = evaluationModelChoices([
      provider({ provider_id: 'a' }),
      provider({ provider_id: 'b', endpoint: 'http://127.0.0.1:22468' }),
      provider({ provider_id: 'unchecked', health_status: 'not_checked' }),
      provider({ provider_id: 'disabled', enabled: false }),
    ], 'chat')
    expect(choices).toHaveLength(2)
    expect(choices.map((item) => item.provider_id)).toEqual(['a', 'b'])
    expect(new Set(choices.map((item) => item.value)).size).toBe(2)
  })

  it('draft-tests a system without saving it first and carries unsaved credentials', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ status: 'passed', config_digest: 'sha256:draft', tested_at: '2026-09-12T00:00:00Z', worker: { status: 'passed', message: 'ready' }, model: { status: 'passed', message: 'ready' }, embedding: { status: 'passed', message: 'ready' } }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.testProductSystemDraft({ system_id: 'lightrag', display_name: 'Draft', profile_id: 'lightrag', profile_version: '1.0.2', execution_provider: 'local', logical_endpoint_ref: 'ollama.local' }, { LLM_BINDING_API_KEY: 'secret' })
    expect(fetchMock).toHaveBeenCalledOnce()
    const [url, init] = fetchMock.mock.calls[0]
    expect(new URL(String(url)).pathname).toBe('/api/v1/product/systems/test-draft')
    expect(JSON.parse(String(init?.body))).toEqual({
      connection: expect.objectContaining({ profile_version: '1.0.2' }),
      secrets: { LLM_BINDING_API_KEY: 'secret' },
    })
  })

  it('sends a typed admission review and exact quality decision body', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.reviewAuthoringTargetAdmission('dataset-a', 'target-a', 'PASS', 'reviewer-a', 'Verified the primary evidence atom.')
    const quality = buildHumanVerifiedDecision('Verified exact payload.', [], {}, requiredQualityDimensions)
    await api.reviewAuthoringCandidate('dataset-a', 'candidate-a', 3, 'accept', 'reviewer-b', '', undefined, undefined, quality)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({ decision: 'PASS', reviewer: 'reviewer-a', reason: 'Verified the primary evidence atom.' })
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toMatchObject({ expected_candidate_version: 3, quality_decision: quality })
  })

  it('sends explicit batch admission and correction-revision requests', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ targets: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.batchAdmitAuthoringTargets('dataset-a', ['target-a', 'target-b'], 'reviewer-a', 'verified together')
    await api.createAuthoringTargetRevision('dataset-a', 'target-a', 'reviewer-a', 'correct terminal decision')
    expect(new URL(String(fetchMock.mock.calls[0][0])).pathname).toBe('/api/v1/authoring/datasets/dataset-a/targets/admission-reviews/batch')
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({ target_ids: ['target-a', 'target-b'], reviewer: 'reviewer-a', reason: 'verified together' })
    expect(new URL(String(fetchMock.mock.calls[1][0])).pathname).toBe('/api/v1/authoring/datasets/dataset-a/targets/target-a/revisions')
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({ reviewer: 'reviewer-a', reason: 'correct terminal decision' })
  })

  it('reruns the local structural quality check through the explicit candidate endpoint', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.refreshAuthoringCandidateStructuralQualityAssessment('dataset-a', 'candidate-a')
    const [url, init] = fetchMock.mock.calls[0]
    expect(new URL(String(url)).pathname).toBe('/api/v1/authoring/datasets/dataset-a/candidates/candidate-a/quality-assessments/structural')
    expect(init?.method).toBe('POST')
  })

  it('sends provider-bound runtime selections outside adapter overrides', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ draft_id: 'draft-a' }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.saveEvaluationDraft({
      mode: 'basic', dataset_release_id: 'release-a', system_id: 'lightrag', profile_id: 'lightrag', profile_version: '1.0.2', display_name: '',
      generation_provider_id: 'provider-a', generation_model: 'shared-name', embedding_provider_id: 'provider-b', embedding_model: 'embed-a',
      adapter_overrides: { query_mode: 'hybrid' }, query_overrides: {}, metric_overrides: {}, case_ids: null, seed: 0, repetitions: 1,
    })
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body))
    expect(body).toMatchObject({ generation_provider_id: 'provider-a', generation_model: 'shared-name', embedding_provider_id: 'provider-b', embedding_model: 'embed-a' })
    expect(body.adapter_overrides).toEqual({ query_mode: 'hybrid' })
    expect(body.adapter_overrides).not.toHaveProperty('model')
  })

  it('carries fresh consent in every remote authoring request and retry', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.createAuthoringDiscoveryJob('dataset-a', 'remote', true)
    await api.retryAuthoringDiscoveryJob('dataset-a', 'job-a', true)
    await api.createAuthoringGenerationJob('dataset-a', ['target-a'], 'remote', true)
    await api.retryAuthoringGenerationJob('dataset-a', 'job-b', undefined, true)
    await api.generateAuthoringAnswer('dataset-a', 'candidate-a', 2, 'remote', true)
    await api.createAuthoringQualityJob('dataset-a', ['candidate-a'], 'remote', true)
    await api.retryAuthoringQualityJob('dataset-a', 'job-c', undefined, true)
    for (const [, init] of fetchMock.mock.calls) expect(JSON.parse(String(init?.body)).remote_consent).toBe(true)
  })

  it('carries fresh remote consent for semantic case reviews and exposes cancellation', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.semanticReviewCase('run-a', 'case-a', 2, true)
    await api.semanticReviewAnswerSupport('run-a', 'case-a', 2, true)
    await api.cancelSemanticReview('run-a', 'answer-support')
    await api.startSemanticReviewBatch('run-a', 'answer-correctness')
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({ remote_consent: true })
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({ remote_consent: true })
    expect(new URL(String(fetchMock.mock.calls[2][0])).pathname).toBe('/api/v1/runs/run-a/semantic-reviews/answer-support/cancel')
    expect(new URL(String(fetchMock.mock.calls[3][0])).pathname).toBe('/api/v1/runs/run-a/semantic-reviews/answer-correctness')
  })
})
