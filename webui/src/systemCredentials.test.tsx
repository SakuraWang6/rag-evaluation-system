import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiRequestError } from './api'
import { SavedSystemCredentials } from './components/ProductPages'
import { translate } from './i18n'
import { LocaleProvider } from './i18n/LocaleProvider'
import { productSystemCredentialPurpose } from './productFlow'
import type { ProductSystemSummary } from './types'

afterEach(() => vi.unstubAllGlobals())

const system: ProductSystemSummary = {
  system_id: 'local/rag',
  display_name: 'Audit RAG',
  profile_id: 'lightrag',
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
