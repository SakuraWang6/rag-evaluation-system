import { configuredProfile, runtimeModelOwner, type ModelOwner } from './systems/profiles'
import type {
  EvaluationDraft,
  EvaluationDraftRequest,
  FormalDatasetReleaseSummary,
  LLMProviderConfig,
  ProductSystemSummary,
  SystemProfile,
} from './types'
import type { MessageKey } from './i18n'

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

export function draftModelSelection(
  owner: ModelOwner | null,
  generation: EvaluationModelChoice | undefined,
  embedding: EvaluationModelChoice | undefined,
) {
  if (owner === 'worker' || owner === 'service') return {}
  if (!owner || !generation || !embedding) return null
  return {
    generation_provider_id: generation.provider_id,
    generation_model: generation.model,
    embedding_provider_id: embedding.provider_id,
    embedding_model: embedding.model,
  }
}

/** A shared runtime can use only one provider that offers both model roles. */
export function compatibleModelChoices(
  profile: SystemProfile | undefined,
  models: EvaluationModelChoice[],
  embeddings: EvaluationModelChoice[],
  generationValue?: string,
) {
  if (!profile || profile.model_binding === 'worker_managed') return { models: [], embeddings: [] }
  if (profile.model_binding !== 'shared_ollama') return { models, embeddings }
  const localEmbeddings = embeddings.filter((choice) => choice.provider_kind === 'ollama')
  const providers = new Set(localEmbeddings.map((choice) => choice.provider_id))
  const compatible = models.filter((choice) => choice.provider_kind === 'ollama' && providers.has(choice.provider_id))
  // Omit generationValue for the first load. A deliberate blank selection stays blank.
  const generation = generationValue === undefined
    ? compatible[0]
    : compatible.find((choice) => choice.value === generationValue)
  return {
    models: compatible,
    embeddings: localEmbeddings.filter((choice) => choice.provider_id === generation?.provider_id),
  }
}

/** Early UI drafts mirrored retrieval controls into adapter overrides. The query owns them. */
export function draftRetrievalSettings(draft: EvaluationDraft) {
  function value(key: string) {
    const numeric = draft.query_overrides[key] ?? draft.adapter_overrides[key]
    return typeof numeric === 'number' && Number.isFinite(numeric) ? String(numeric) : ''
  }
  return {
    candidateK: value('retrieval_candidate_k'),
    contextK: value('final_context_k'),
    tokenBudget: value('max_context_tokens'),
  }
}

export function productSystemUnavailabilityMessageKey(system: ProductSystemSummary): MessageKey | null {
  if (system.profile_available && system.readiness_current) return null
  return system.profile_available
    ? 'product.wizard.systemNeedsCheck'
    : 'product.wizard.systemProfileUnavailable'
}

/** The wizard may edit a saved draft only if its controls can represent every setting. */
export function requiresReadOnlyDraft(draft: EvaluationDraft, profile: SystemProfile | undefined): boolean {
  if (draft.case_ids !== null || Object.keys(draft.metric_overrides).length) return true
  const advanced = draft.mode === 'advanced'
  if (!advanced && (draft.seed !== 0 || draft.repetitions !== 1)) return true
  if (!Number.isSafeInteger(draft.seed) || draft.seed < 0 || !Number.isSafeInteger(draft.repetitions)) return true
  const timeout = profile?.query_timeout_min_seconds
  for (const [key, value] of Object.entries(draft.adapter_overrides)) {
    if (key === 'query_mode' && typeof value === 'string' && profile?.query_modes.includes(value)) continue
    if (key === 'query_timeout_seconds' && advanced && timeout != null && typeof value === 'number' && Number.isSafeInteger(value) && value >= timeout) continue
    return true
  }
  for (const [key, value] of Object.entries(draft.query_overrides)) {
    if (!advanced) return true
    if (key === 'generate_answer' && typeof value === 'boolean') continue
    if (['retrieval_candidate_k', 'final_context_k', 'max_context_tokens'].includes(key)
      && typeof value === 'number' && Number.isSafeInteger(value) && value > 0) continue
    return true
  }
  return false
}

export function newRunFromDraft(draft: EvaluationDraft): EvaluationDraftRequest {
  const { runtime_model_selection: models } = draft
  return {
    mode: draft.mode,
    dataset_release_id: draft.dataset_release_id,
    system_id: draft.system_id,
    ...(draft.connection_id && { connection_id: draft.connection_id }),
    profile_id: draft.profile_id,
    profile_version: draft.profile_version,
    display_name: draft.display_name,
    adapter_overrides: draft.adapter_overrides,
    query_overrides: draft.query_overrides,
    metric_overrides: draft.metric_overrides,
    case_ids: draft.case_ids,
    seed: draft.seed,
    repetitions: draft.repetitions,
    ...(models && {
      generation_provider_id: models.generation.provider_id,
      generation_model: models.generation.model,
      embedding_provider_id: models.embedding.provider_id,
      embedding_model: models.embedding.model,
    }),
  }
}

export function isEvaluationDraftRestorable(
  draft: EvaluationDraft,
  releases: FormalDatasetReleaseSummary[],
  systems: ProductSystemSummary[],
  generationChoices: EvaluationModelChoice[],
  embeddingChoices: EvaluationModelChoice[],
  profiles: SystemProfile[],
): boolean {
  const release = releases.find((candidate) => candidate.release_id === draft.dataset_release_id)
  const readySystem = systems.find((candidate) => (
    candidate.system_id === draft.system_id
    && (candidate.connection_id ?? null) === (draft.connection_id ?? null)
    && candidate.profile_id === draft.profile_id
    && candidate.profile_version === draft.profile_version
    && !productSystemUnavailabilityMessageKey(candidate)
  ))
  const profile = configuredProfile(profiles, readySystem)
  if (!profile || !readySystem || !release?.runnable) return false
  const mode = draft.adapter_overrides.query_mode
  if (typeof mode === 'string' && mode && !profile.query_modes.includes(mode)) return false
  if (readySystem.connection_mode === 'direct_service' && !profile.direct_service_supported) return false
  if (runtimeModelOwner(profile, readySystem.connection_mode) !== 'platform') return !draft.runtime_model_selection
  const generation = draft.runtime_model_selection?.generation
  const embedding = draft.runtime_model_selection?.embedding
  if (!generation || !embedding) return false
  const generationValue = `${generation.provider_id}\u001f${generation.model}`
  const embeddingValue = `${embedding.provider_id}\u001f${embedding.model}`
  const options = compatibleModelChoices(profile, generationChoices, embeddingChoices, generationValue)
  return options.models.some((choice) => choice.value === generationValue)
    && options.embeddings.some((choice) => choice.value === embeddingValue)
}
