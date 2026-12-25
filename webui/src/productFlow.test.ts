import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './api'
import { runtimeModelOwner } from './systems/profiles'
import { detectedProviderModelCounts, llmProviderDraftHasChanges } from './components/ProductPages'
import {
  compatibleModelChoices,
  draftModelSelection,
  draftRetrievalSettings,
  evaluationModelChoices,
  isEvaluationDraftRestorable,
  productSystemUnavailabilityMessageKey,
} from './productFlow'
import type {
  EvaluationDraft,
  FormalDatasetReleaseSummary,
  LLMProviderConfig,
  ProductSystemSummary,
  SystemProfile,
} from './types'

afterEach(() => vi.unstubAllGlobals())

const provider = (patch: Partial<LLMProviderConfig>): LLMProviderConfig => ({
  provider_id: 'local-a',
  display_name: 'Local A',
  kind: 'ollama',
  review_transport: 'local',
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
  system_id: 'sample',
  display_name: 'Sample',
  profile_id: 'sample',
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

const profile: SystemProfile = {
  profile_id: 'sample', profile_version: '1.0.2', display_name: 'Sample',
  system_id: 'sample', adapter_id: 'sample', default_logical_endpoint: 'ollama.local',
  docker_available: true, query_modes: ['reranked'], query_timeout_min_seconds: 30,
  direct_service_supported: true, managed_credential_keys: [], model_binding: 'independent', is_latest: true,
}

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

  it('filters both model roles by binding capability for a third-party profile', () => {
    const providers = [
      provider({ provider_id: 'remote', kind: 'openai_compatible' }),
      provider({ provider_id: 'chat-only', available_embedding_models: [] }),
      provider({ provider_id: 'a' }),
      provider({ provider_id: 'b' }),
    ]
    const models = evaluationModelChoices(providers, 'chat')
    const embeddings = evaluationModelChoices(providers, 'embedding')
    expect(compatibleModelChoices(undefined, models, embeddings)).toEqual({ models: [], embeddings: [] })
    expect(compatibleModelChoices(profile, models, embeddings)).toEqual({ models, embeddings })

    const shared = { ...profile, model_binding: 'shared_ollama' as const }
    const first = compatibleModelChoices(shared, models, embeddings)
    expect(first.models.map((item) => item.provider_id)).toEqual(['a', 'b'])
    expect(first.embeddings.map((item) => item.provider_id)).toEqual(['a'])
    expect(compatibleModelChoices(shared, models, embeddings, first.models[1].value).embeddings)
      .toEqual(embeddings.filter((item) => item.provider_id === 'b'))
    expect(compatibleModelChoices(shared, models, embeddings, '').embeddings).toEqual([])
    expect(compatibleModelChoices(shared, models, embeddings, models[0].value).embeddings).toEqual([])
  })

  it('sends only platform-owned generation and embedding choices, even after switching profiles', () => {
    const managed = { ...profile, model_binding: 'worker_managed' as const }
    const models = evaluationModelChoices([provider({})], 'chat')
    const embeddings = evaluationModelChoices([provider({})], 'embedding')
    expect(compatibleModelChoices(managed, models, embeddings)).toEqual({ models: [], embeddings: [] })
    const owner = runtimeModelOwner(managed, 'managed_worker')
    expect(owner).toEqual('worker')
    expect(draftModelSelection(owner, undefined, undefined)).toEqual({})
    expect(draftModelSelection(owner, models[0], embeddings[0])).toEqual({})
    expect(draftModelSelection('service', models[0], embeddings[0])).toEqual({})
    expect(draftModelSelection('platform', undefined, undefined)).toBeNull()
    expect(draftModelSelection('platform', models[0], embeddings[0])).toEqual({
      generation_provider_id: 'local-a', generation_model: 'same-model',
      embedding_provider_id: 'local-a', embedding_model: 'same-embedding',
    })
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
      draft_id: 'draft-a', draft_digest: 'sha256:' + 'a'.repeat(64), finalized: false,
      created_at: '2026-09-12T00:00:00Z', updated_at: '2026-09-12T00:00:00Z',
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
    expect(isEvaluationDraftRestorable(draft, [release], [readySystem], generationChoices, embeddingChoices, [profile])).toBe(true)
    const named = { ...draft, connection_id: 'trial-A' }
    const readyA = { ...readySystem, connection_id: 'trial-A' }
    const readyB = { ...readySystem, connection_id: 'trial-B' }
    const restores = (value: EvaluationDraft, systems: ProductSystemSummary[]) =>
      isEvaluationDraftRestorable(value, [release], systems, generationChoices, embeddingChoices, [profile])
    expect(restores(named, [readySystem, readyB])).toBe(false)
    expect(restores(named, [readyB, readyA])).toBe(true)
    expect(restores(draft, [readyB, readyA])).toBe(false)
    expect(isEvaluationDraftRestorable(draft, [release], [productSystem({ profile_available: false, readiness_current: false })], generationChoices, embeddingChoices, [profile])).toBe(false)
    expect(isEvaluationDraftRestorable(draft, [{ ...release, runnable: false }], [readySystem], generationChoices, embeddingChoices, [profile])).toBe(false)
    expect(isEvaluationDraftRestorable(draft, [release], [readySystem], [], embeddingChoices, [profile])).toBe(false)
    expect(isEvaluationDraftRestorable(draft, [release], [readySystem], generationChoices, embeddingChoices, [])).toBe(false)
    const oldMode = { ...draft, adapter_overrides: { query_mode: 'retired' } }
    expect(isEvaluationDraftRestorable(oldMode, [release], [readySystem], generationChoices, embeddingChoices, [profile])).toBe(false)
    const crossProvider = {
      ...draft,
      runtime_model_selection: {
        generation: draft.runtime_model_selection!.generation,
        embedding: { ...draft.runtime_model_selection!.embedding, provider_id: 'other' },
      },
    }
    const otherEmbeddings = evaluationModelChoices([provider({ provider_id: 'other' }), provider({})], 'embedding')
    expect(isEvaluationDraftRestorable(crossProvider, [release], [readySystem], generationChoices, otherEmbeddings, [profile])).toBe(true)
    expect(isEvaluationDraftRestorable(crossProvider, [release], [readySystem], generationChoices, otherEmbeddings, [
      { ...profile, model_binding: 'shared_ollama' },
    ])).toBe(false)
    expect(draftRetrievalSettings({
      ...draft,
      adapter_overrides: { retrieval_candidate_k: 10, final_context_k: 3 },
      query_overrides: { retrieval_candidate_k: 15, max_context_tokens: 2000 },
    })).toEqual({ candidateK: '15', contextK: '3', tokenBudget: '2000' })
    const directSystem = productSystem({
      connection_mode: 'direct_service',
      service_url: 'http://127.0.0.1:49153',
      provenance_capability: 'answer_only',
    })
    const directDraft: EvaluationDraft = {
      ...draft,
      runtime_model_selection: null,
    }
    const workerProfile = { ...profile, model_binding: 'worker_managed' as const }
    expect(isEvaluationDraftRestorable(directDraft, [release], [readySystem], [], [], [workerProfile])).toBe(true)
    expect(isEvaluationDraftRestorable(draft, [release], [readySystem], generationChoices, embeddingChoices, [workerProfile])).toBe(false)
    expect(isEvaluationDraftRestorable(directDraft, [release], [directSystem], [], [], [profile])).toBe(true)
    expect(isEvaluationDraftRestorable(draft, [release], [directSystem], generationChoices, embeddingChoices, [profile])).toBe(false)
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
    await api.testProductSystemDraft({ system_id: 'sample', display_name: 'Draft', profile_id: 'sample', profile_version: '1.0.2', execution_provider: 'local', logical_endpoint_ref: 'ollama.local' }, { LLM_BINDING_API_KEY: 'secret' })
    expect(fetchMock).toHaveBeenCalledOnce()
    const [url, init] = fetchMock.mock.calls[0]
    expect(new URL(String(url)).pathname).toBe('/api/v1/product/systems/test-draft')
    expect(JSON.parse(String(init?.body))).toEqual({
      connection: expect.objectContaining({ profile_version: '1.0.2' }),
      secrets: { LLM_BINDING_API_KEY: 'secret' },
    })
  })

  it('sends provider-bound runtime selections outside adapter overrides', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ draft_id: 'draft-a' }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.saveEvaluationDraft({
      mode: 'basic', dataset_release_id: 'release-a', system_id: 'sample', profile_id: 'sample', profile_version: '1.0.2', display_name: '',
      generation_provider_id: 'provider-a', generation_model: 'shared-name', embedding_provider_id: 'provider-b', embedding_model: 'embed-a',
      adapter_overrides: { query_mode: 'reranked' }, query_overrides: {}, metric_overrides: {}, case_ids: null, seed: 0, repetitions: 1,
    })
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body))
    expect(body).toMatchObject({ generation_provider_id: 'provider-a', generation_model: 'shared-name', embedding_provider_id: 'provider-b', embedding_model: 'embed-a' })
    expect(body.adapter_overrides).toEqual({ query_mode: 'reranked' })
    expect(body.adapter_overrides).not.toHaveProperty('model')
  })
})
