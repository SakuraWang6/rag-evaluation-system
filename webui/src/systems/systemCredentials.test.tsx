import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiRequestError } from '../api'
import { OverviewPage } from '../components/ProductPages'
import { RuntimeModelFields } from './RuntimeModelFields'
import { ReadinessChecks, SavedSystemCredentials, SystemProfilePicker } from './SystemsPage'
import { translate } from '../i18n'
import { LocaleProvider } from '../i18n/LocaleProvider'
import {
  connectionCredentialKeys,
  connectionKey,
  newConnectionAllowed,
  defaultSystemProfileKey,
  productSystemCheckMessageKey,
  productSystemCredentialPurpose,
  visibleSystemProfiles,
} from './profiles'
import type { ProductSystemSummary, SystemProfile } from '../types'

afterEach(() => vi.unstubAllGlobals())

const system: ProductSystemSummary = {
  system_id: 'local/rag',
  display_name: 'Audit RAG',
  profile_id: 'sample',
  profile_version: '1.0.0',
  execution_provider: 'local',
  logical_endpoint_ref: 'ollama.local',
  configuration_digest: 'sha256:configuration',
  secret_keys: ['LLM_BINDING_API_KEY', 'EMBEDDING_BINDING_API_KEY'],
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
}

const profile: SystemProfile = {
  profile_id: 'sample', profile_version: '1.0.2', display_name: 'Sample RAG',
  system_id: system.system_id, adapter_id: 'sample', default_logical_endpoint: 'ollama.local',
  docker_available: false, query_modes: ['experimental'], query_timeout_min_seconds: null,
  direct_service_supported: true, direct_service_credential_key: 'SAMPLE_API_KEY',
  managed_credential_keys: ['EMBEDDING_BINDING_API_KEY'], model_binding: 'independent', is_latest: true,
}

describe('adapter profile discovery', () => {
  it('keeps an empty installation neutral even when several adapters are registered', () => {
    const other = { ...profile, system_id: 'other', profile_id: 'other', profile_version: '99.0.0' }
    expect(defaultSystemProfileKey([], [])).toEqual('')
    expect(defaultSystemProfileKey([profile, other], [])).toEqual('')
    const empty = renderToStaticMarkup(<LocaleProvider>
      <SystemProfilePicker profiles={[]} value="" disabled={false} onChange={() => undefined} />
    </LocaleProvider>)
    expect(empty).toContain('Select an adapter and version')
    expect(empty).toContain('disabled=""')
    expect(empty).not.toContain('Sample RAG')
  })

  it('prompts for a connection instead of enabling a run with only a published dataset', () => {
    const html = renderToStaticMarkup(<LocaleProvider>
      <OverviewPage
        formalDatasets={{ releases: [{
          release_id: 'test', dataset_id: 'test', name: 'Test release', version: '1.0.0',
          release_digest: 'sha256:release', parent_release_id: null, case_count: 1, gold_count: 1,
          canonical_digest: 'sha256:canonical', validation_report_digest: 'sha256:validation',
          runnable: true, runtime_reason: null,
        }] }}
        systems={[]} runs={0} onNewEvaluation={() => undefined} onAddDataset={() => undefined}
        onAddSystem={() => undefined}
      />
    </LocaleProvider>)
    expect(html).toContain('Add RAG system')
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>New evaluation/)
    expect(html).not.toContain('Ready for an evaluation')
  })

  it('keeps the exact configured profile and exposes the current one for upgrades', () => {
    const saved = { ...profile, profile_version: system.profile_version, is_latest: false }
    const unused = { ...saved, profile_version: '1.0.1' }
    const profiles = [saved, unused, profile]
    expect(defaultSystemProfileKey(profiles, [])).toBe('sample@1.0.2')
    const selected = defaultSystemProfileKey(profiles, [system])
    expect(selected).toBe('sample@1.0.0')
    const visible = visibleSystemProfiles(profiles, [system])
    const html = renderToStaticMarkup(<LocaleProvider>
      <SystemProfilePicker profiles={visible} value={selected} disabled={false} onChange={() => undefined} />
    </LocaleProvider>)
    expect(html).toContain('Sample RAG · 1.0.2')
    expect(html).toContain('Sample RAG · 1.0.0 · older configured version')
    expect(html).not.toContain('1.0.1')
  })

  it('keeps connection identities disjoint on a shared target', () => {
    const named = { ...system, connection_id: 'trial-A' }
    const known = [system, named]
    expect(connectionKey(system)).toBe(system.system_id)
    expect(connectionKey(named)).toBe('trial-A')
    expect(newConnectionAllowed('trial-B', known, [profile])).toBe(true)
    for (const id of ['trial-a', '', 'bad/slug', 'a'.repeat(129), 'target']) {
      expect(newConnectionAllowed(id, known, [{ ...profile, system_id: 'target' }])).toBe(false)
    }
  })

  it('offers only credentials declared by the chosen adapter and connection mode', () => {
    expect(connectionCredentialKeys(profile, 'direct_service')).toEqual(['SAMPLE_API_KEY'])
    expect(connectionCredentialKeys(profile, 'managed_worker')).toEqual(['EMBEDDING_BINDING_API_KEY'])
    expect(connectionCredentialKeys({ ...profile, direct_service_supported: false }, 'direct_service')).toEqual([])
    expect(connectionCredentialKeys({ ...profile, managed_credential_keys: [] }, 'managed_worker')).toEqual([])
    expect(connectionCredentialKeys(undefined, 'managed_worker')).toEqual([])
  })

  it('does not ask for models or imply external-service checks on a self-contained Worker', () => {
    const passed = { status: 'passed' as const, message: 'Worker ready' }
    const unused = { status: 'passed' as const, message: 'no probe' }
    const html = renderToStaticMarkup(<LocaleProvider>
      <RuntimeModelFields
        owner="worker" binding="worker_managed" models={[]} embeddings={[]} generation="" embedding=""
        onModelChange={() => undefined} onEmbeddingChange={() => undefined}
      />
      <ReadinessChecks owner="worker" worker={passed} model={unused} embedding={unused} />
    </LocaleProvider>)
    expect(html).toContain('Worker manages its own runtime')
    expect(html).toContain('Worker ready')
    expect(html).not.toContain('no probe')
    expect(html).not.toContain('existing RAG service')
    expect(html).not.toContain('<select')
  })

  it('localizes stable direct-mode readiness statements but preserves failure diagnostics', () => {
    expect(productSystemCheckMessageKey('direct_service', 'worker', 'passed')).toBe('product.systems.directBridgeReady')
    expect(productSystemCheckMessageKey('direct_service', 'generation_model', 'passed')).toBe('product.systems.directServiceHealthPassed')
    expect(productSystemCheckMessageKey('direct_service', 'embedding_model', 'passed')).toBe('product.systems.directProvenanceUnavailable')
    expect(productSystemCheckMessageKey('direct_service', 'generation_model', 'failed')).toBeNull()
    expect(productSystemCheckMessageKey('managed_worker', 'generation_model', 'passed')).toBeNull()
  })
})

describe('saved system credentials', () => {
  it('sends the loaded system version on save and reports server conflicts structurally', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({
      detail: 'system changed since it was loaded',
    }), {
      status: 409,
      headers: { 'Content-Type': 'application/json' },
    }))
    vi.stubGlobal('fetch', fetchMock)

    const result = api.saveProductSystem({
      system_id: system.system_id,
      display_name: system.display_name,
      profile_id: system.profile_id,
      profile_version: system.profile_version,
      execution_provider: system.execution_provider,
      logical_endpoint_ref: system.logical_endpoint_ref,
    }, {}, system.updated_at)
    await expect(result).rejects.toEqual(expect.objectContaining({
      name: 'ApiRequestError',
      status: 409,
      message: 'system changed since it was loaded',
    } satisfies Partial<ApiRequestError>))

    const [, init] = fetchMock.mock.calls[0]
    expect(JSON.parse(String(init?.body))).toEqual({
      connection: expect.objectContaining({ system_id: system.system_id }),
      secrets: {},
      expected_updated_at: system.updated_at,
    })
  })

  it('renders user-facing purposes and never exposes environment identifiers as values', () => {
    const html = renderToStaticMarkup(
      <LocaleProvider>
        <SavedSystemCredentials system={system} busyKey="" disabled={false} onRevoke={() => undefined} />
      </LocaleProvider>,
    )

    expect(html).toContain('Saved credential purposes')
    expect(html).toContain('Primary generation model API key')
    expect(html).toContain('Embedding model API key')
    expect(html).toContain('Saved locally · value hidden')
    expect(html).not.toContain('LLM_BINDING_API_KEY')
    expect(html).not.toContain('EMBEDDING_BINDING_API_KEY')
  })

  it('shows the active revocation and locks every credential action while busy', () => {
    const html = renderToStaticMarkup(
      <LocaleProvider>
        <SavedSystemCredentials
          system={system}
          busyKey={`local/rag\u001fLLM_BINDING_API_KEY`}
          disabled
          onRevoke={() => undefined}
        />
      </LocaleProvider>,
    )

    expect(html).toContain('Revoking…')
    expect(html.match(/disabled=""/g)).toHaveLength(2)
  })

  it('maps every supported environment key to a credential purpose', () => {
    expect(productSystemCredentialPurpose('LLM_BINDING_API_KEY')).toBe('generation')
    expect(productSystemCredentialPurpose('QUERY_LLM_BINDING_API_KEY')).toBe('query_generation')
    expect(productSystemCredentialPurpose('EMBEDDING_BINDING_API_KEY')).toBe('embedding')
    expect(productSystemCredentialPurpose('LEGACY_KEY')).toBe('other')
  })

  it('makes destructive scope and consequences explicit before revocation', () => {
    const prompt = translate('en-US', 'product.systems.revokeSecretConfirm', {
      name: 'Audit RAG',
      purpose: 'Embedding model API key',
    })
    expect(prompt).toContain('Audit RAG')
    expect(prompt).toContain('Embedding model API key')
    expect(prompt).toContain('deleted from local secure storage')
    expect(prompt).toContain('Historical runs are unchanged')
  })

  it('deletes exactly one encoded credential binding and sends no secret body', async () => {
    const updated = { ...system, secret_keys: ['EMBEDDING_BINDING_API_KEY'], readiness_current: false }
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify(updated), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }))
    vi.stubGlobal('fetch', fetchMock)

    await expect(api.removeProductSystemSecret('local/rag', 'LLM_BINDING_API_KEY', system.updated_at)).resolves.toEqual(updated)

    expect(fetchMock).toHaveBeenCalledOnce()
    const [url, init] = fetchMock.mock.calls[0]
    expect(new URL(String(url)).pathname).toBe('/api/v1/product/systems/local%2Frag/secrets/LLM_BINDING_API_KEY')
    expect(new URL(String(url)).searchParams.get('expected_updated_at')).toBe(system.updated_at)
    expect(init?.method).toBe('DELETE')
    expect(init?.body).toBeUndefined()
  })
})
