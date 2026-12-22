import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './api'
import { detectedProviderModelCounts, llmProviderDraftHasChanges } from './components/ProductPages'
import {
  defaultSystemProfileKey,
  evaluationModelChoices,
  isEvaluationDraftRestorable,
  productSystemCheckMessageKey,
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
})
