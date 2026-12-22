import type {
  EvaluationDraft,
  FormalDatasetReleaseSummary,
  LLMProviderConfig,
  ProductSystemSummary,
  SystemProfile,
} from './types'
import type { MessageKey } from './i18n'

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
