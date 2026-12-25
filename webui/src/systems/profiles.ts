import type { MessageKey } from '../i18n'
import type { ProductSystemSummary, SystemProfile } from '../types'

export function connectionKey(system: Pick<ProductSystemSummary, 'system_id' | 'connection_id'>): string {
  return system.connection_id ?? system.system_id
}

export function newConnectionAllowed(id: string, systems: ProductSystemSummary[], profiles: SystemProfile[]): boolean {
  return /^[A-Za-z0-9_-]{1,128}$/.test(id)
    && !systems.some(system => connectionKey(system).toLowerCase() === id.toLowerCase())
    && !profiles.some(profile => profile.system_id.toLowerCase() === id.toLowerCase())
}

export function profileKey(profile: Pick<SystemProfile, 'profile_id' | 'profile_version'>): string {
  return `${profile.profile_id}@${profile.profile_version}`
}

export function configuredProfile(profiles: SystemProfile[], system: ProductSystemSummary | undefined) {
  if (!system) return undefined
  return profiles.find((profile) => profile.system_id === system.system_id && profileKey(profile) === profileKey(system))
}

export type ModelOwner = 'worker' | 'service' | 'platform'

export function runtimeModelOwner(profile: SystemProfile | undefined, mode: ProductSystemSummary['connection_mode']): ModelOwner | null {
  if (!profile) return null
  if (mode === 'direct_service') return 'service'
  return profile.model_binding === 'worker_managed' ? 'worker' : 'platform'
}

/** Keep already-configured versions selectable alongside each adapter's current profile. */
export function visibleSystemProfiles(profiles: SystemProfile[], systems: ProductSystemSummary[]): SystemProfile[] {
  return profiles.filter((profile) => profile.is_latest || systems.some((system) =>
    system.system_id === profile.system_id && profileKey(system) === profileKey(profile)))
}

/** Versions are comparable within one profile only. Never rank unrelated adapters by semver. */
export function defaultSystemProfileKey(profiles: SystemProfile[], systems: ProductSystemSummary[]): string {
  const configured = [...systems].sort((left, right) => right.updated_at.localeCompare(left.updated_at))
  for (const system of configured) {
    if (configuredProfile(profiles, system)) return profileKey(system)
  }
  const current = profiles.filter((profile) => profile.is_latest)
  return current.length === 1 ? profileKey(current[0]) : ''
}

export function connectionCredentialKeys(
  profile: SystemProfile | undefined,
  mode: ProductSystemSummary['connection_mode'],
): string[] {
  if (!profile) return []
  if (mode === 'direct_service') {
    return profile.direct_service_supported && profile.direct_service_credential_key
      ? [profile.direct_service_credential_key]
      : []
  }
  return profile.managed_credential_keys ?? []
}

export type ProductSystemCredentialPurpose = 'service_access' | 'generation' | 'query_generation' | 'embedding' | 'other'

/** Convert server-owned environment identifiers into safe, user-facing purposes. */
export function productSystemCredentialPurpose(environmentKey: string): ProductSystemCredentialPurpose {
  if (environmentKey === 'LLM_BINDING_API_KEY') return 'generation'
  if (environmentKey === 'QUERY_LLM_BINDING_API_KEY') return 'query_generation'
  if (environmentKey === 'EMBEDDING_BINDING_API_KEY') return 'embedding'
  if (environmentKey.endsWith('_API_KEY')) return 'service_access'
  return 'other'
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
