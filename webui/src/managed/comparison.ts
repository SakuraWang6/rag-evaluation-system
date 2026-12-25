import { startConflicts, type Preview, type Registration } from './types'

// This is a display boundary. Never spread a plan, a policy or an arbitrary
// nested response into the review. Missing observations remain explicit.
const object = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
const list = (value: unknown): unknown[] => Array.isArray(value) ? value : []
const oneOf = (value: unknown, allowed: readonly string[]) =>
  typeof value === 'string' && allowed.includes(value) ? value : null
const flag = (value: unknown) => typeof value === 'boolean' ? value : null
const count = (value: unknown, min = 0) =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= min ? value : null
// The control plane freezes Worker query limits as positive signed 32-bit integers.
const queryLimit = (value: unknown) => {
  const limit = count(value, 1)
  return limit != null && limit <= 2_147_483_647 ? limit : null
}
const rate = (value: unknown) => typeof value === 'number' && value >= 0 && value <= 1 ? value : null
const match = (value: unknown, pattern: RegExp) => typeof value === 'string' && pattern.test(value) ? value : null
const digest = (value: unknown) => match(value, /^sha256:[a-f0-9]{64}$/)
const uuid = (value: unknown) => match(value, /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i)
const unsafe = /\.\.|eyJ[\w-]+\.[\w-]+\.[\w-]+|authorization|(?:^|[./@:_+-])(?:sk-|gh[oprsu]_|github_pat_|xox[baprs]-|(?:AKIA|ASIA)[A-Z0-9]{16}|bearer|secret|password|passwd|token|api[_-]?key)/i
const id = '[A-Za-z0-9][A-Za-z0-9._+-]{0,127}'
const modelId = new RegExp('^' + id + '/(?:' + id + '/)?' + id + '(?::' + id + ')?@' + id + '$')
const identity = (value: unknown) => typeof value === 'string' && !unsafe.test(value)
  ? match(value, /^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$/) : null
const model = (value: unknown) => typeof value === 'string' && !unsafe.test(value)
  ? match(value, modelId) : null

// Do not display even part of an exception reason when it looks like a private
// path, a credential or a pasted record.
export function visibleReason(value: unknown) {
  if (typeof value !== 'string' || !value.trim()) return null
  const text = value.normalize('NFKC')
  if (/[\\{}]|(?:^|[^a-z0-9])\/\S|(?:^|\s)\S+\/\S+\/\S+|%2f|%5c/i.test(text)
    || /密钥|口令|令牌|密码|私钥|api\s+key|private\s+key/i.test(text)
    || text.split(/[^a-z0-9._+-]+/i).some(word => unsafe.test(word))) return null
  return value
}

const codes = ['A', 'B', 'C', 'D', 'baseline', 'candidate']
const classifications = ['EXPLORATORY', 'CONFIRMATORY']
const controlNames = ['release', 'cases', 'seed', 'repetitions', 'query', 'resources', 'generation', 'embedding',
  'worker', 'index', 'profile', 'adapter_config']
const protocols = new Map([
  ['native-context/1', { pair: ['A', 'B'], treatment: 'adapter.context_policy' }],
  ['hybrid-version/1', { pair: ['baseline', 'candidate'], treatment: 'system.system_config_digest' }],
])

// Only the role agreed by both server-validated protocol snapshots can
// authorize a mode or metering name. Never substitute it for an observation.
function roleDefinition(code: string, protocol: Record<string, unknown>, frozen: Record<string, unknown>) {
  const declared = object(object(protocol.roles)[code])
  const pinned = object(object(frozen.roles)[code])
  if (['role', 'adapter', 'mode', 'context', 'index', 'metering'].some(key => declared[key] !== pinned[key])) return null
  const role = oneOf(declared.role, ['baseline', 'candidate', 'reference'])
  const mode = match(identity(declared.mode), /^[a-z][a-z0-9_-]{0,63}$/)
  const index = oneOf(declared.index, ['source', 'mount', 'fresh', 'none'])
  const metering = match(declared.metering, /^[a-z][a-z0-9_-]{0,63}\/[1-9][0-9]{0,5}$/)
  const context = oneOf(declared.context, ['native', 'protected_text_kg'])
  if (!role || !identity(declared.adapter) || !mode || !index || !metering || unsafe.test(metering)
    || (declared.context != null && !context)) return null
  return { role, mode, index, metering, context }
}

function arm(raw: Record<string, unknown>, code: string, config: unknown,
  definition: NonNullable<ReturnType<typeof roleDefinition>>) {
  const candidates = queryLimit(raw.retrieval_candidate_k)
  const contexts = queryLimit(raw.final_context_k)
  return {
    code, role: oneOf(raw.role, [definition.role]),
    adapter_id: identity(raw.adapter_id), system_id: identity(raw.system_id),
    system_version: identity(raw.system_version), adapter_version: identity(raw.adapter_version),
    config_digest: digest(config), system_digest: digest(raw.system_digest),
    worker_identity_digest: digest(raw.worker_identity_digest), comparison_digest: digest(raw.comparison_digest),
    model_lock_digest: digest(raw.model_lock_digest), scorer_digest: digest(raw.scorer_digest),
    deployment_digest: digest(raw.deployment_digest), target_source_digest: digest(raw.target_source_digest),
    answer_scorer_version: identity(raw.answer_scorer_version),
    temperature: typeof raw.temperature === 'number' && Number.isFinite(raw.temperature) ? raw.temperature : null,
    retrieval_candidate_k: candidates,
    final_context_k: candidates != null && contexts != null && contexts > candidates ? null : contexts,
    max_context_tokens: queryLimit(raw.max_context_tokens),
    query_mode: oneOf(raw.query_mode, [definition.mode]),
    context_policy: definition.context ? oneOf(raw.context_policy, [definition.context]) : null,
    generation_model: model(raw.generation_model), embedding_model: model(raw.embedding_model),
    embedding_dimension: count(raw.embedding_dimension, 1), seed: count(raw.seed), repetitions: count(raw.repetitions, 1),
    formal_latency: flag(raw.formal_latency), warmup_queries: count(raw.warmup_queries),
    index: oneOf(raw.index, [definition.index]),
    metering: oneOf(raw.metering, [definition.metering]),
  }
}

// Both methods can occur in already published reports. A new approval requires v2.
const inferenceMethods = {
  'document-bootstrap/1': { test: 'centered_bootstrap_greater', interval: 'bonferroni_basic' },
  'document-bootstrap/2': { test: 'hoeffding_guarded_bootstrap_greater', interval: 'bonferroni_basic_hoeffding' },
} as const

export function methodVersion(method: unknown, test: unknown, interval?: unknown) {
  if (method !== 'document-bootstrap/1' && method !== 'document-bootstrap/2') return null
  const expected = inferenceMethods[method]
  return test === expected.test && (interval === undefined || interval === expected.interval) ? method : null
}

function sameList(raw: unknown, expected: unknown[]) {
  return Array.isArray(raw) && raw.length === expected.length && raw.every((item, i) => item === expected[i])
}

const queryLimits = ['retrieval_candidate_k', 'final_context_k', 'max_context_tokens'] as const

function inconsistentArms(rows: Record<string, unknown>[], arms: ReturnType<typeof arm>[], pair: (string | null)[]) {
  if (rows.length !== arms.length) return true
  const [baseline, candidate] = pair.map(code => arms.find(item => item.code === code))
  if (baseline?.role !== 'baseline' || candidate?.role !== 'candidate'
      || queryLimits.some(key => baseline[key] !== candidate[key])) return true
  return arms.some(item => {
    const row = rows.find(raw => raw.code === item.code)
    if (!row || !item.role || !item.index || !item.metering || !item.config_digest || row.config_digest !== item.config_digest) return true
    if (queryLimits.some(key => item[key] == null)) return true
    // A missing observation is different from an invalid value.
    if (Object.entries(item).some(([key, value]) => value == null && row[key] != null)) return true
    return ['seed', 'repetitions', 'formal_latency', 'warmup_queries'].some(key =>
      row[key] != null && rows[0][key] != null && row[key] !== rows[0][key])
  })
}

export function projectExecution(record: Preview | Registration) {
  const frozen = object(record.comparison)
  const supported = frozen.version === 'execution-comparison/1' && frozen.conflict == null
  const comparison = supported ? frozen : {}
  const policy = object(record.execution_policy)
  const analysis = object(record.analysis)
  const inference = object(analysis.inference)
  const rules = object(inference.domains)
  const data = oneOf(inference.data_kind, ['SYNTHETIC', 'PUBLIC_HOLDOUT'])
  const design = oneOf(record.design_classification, classifications)
  const classification = oneOf(record.classification, classifications)
  const protocol = oneOf(comparison.protocol_version, [...protocols.keys()])
  const expected = protocols.get(protocol ?? '')
  const treatment = oneOf(comparison.treatment, [...protocols.values()].map(item => item.treatment))
  const pair = list(comparison.pair).map(item => oneOf(item, codes))
  const controls = list(comparison.controls).map(item => oneOf(item, controlNames))
  const bootstrapSeed = count(comparison.bootstrap_seed)
  const method = methodVersion(inference.version, inference.primary_test)
  const configs = object(record.arms)
  const rows = list(comparison.arms).map(object)
  const declared = object(record.protocol)
  const pinned = object(analysis.protocol)
  const arms = codes.flatMap(code => {
    const row = rows.find(item => item.code === code)
    if (!row || !Object.hasOwn(configs, code)) return []
    const definition = roleDefinition(code, declared, pinned)
    return definition ? [arm(row, code, configs[code], definition)] : []
  })
  const contractMismatch = [declared, pinned].some(contract =>
    protocol !== contract.version || treatment !== contract.treatment
      || !sameList(contract.pair, pair) || !sameList(contract.controls, controls))
  const conflict = !supported || !design || !classification || contractMismatch
    || (classification === 'CONFIRMATORY' && (design !== 'CONFIRMATORY' || 'exception_digest' in record))
    || !expected || !sameList(pair, expected.pair) || treatment !== expected.treatment
    || !controls.length || controls.includes(null) || new Set(controls).size !== controls.length
    || method !== 'document-bootstrap/2' || bootstrapSeed == null || inference.seed !== bootstrapSeed
    || analysis.correction !== 'holm'
    || arms.length !== Object.keys(configs).length || inconsistentArms(rows, arms, pair)
    || ['share_index', 'concurrency', 'failure_policy'].some(key => policy[key] != null && comparison[key] !== policy[key])
  const budgets = list(record.budgets).map(object).map(row => ({
    id: uuid(row.suite_id), left: count(row.batches_remaining),
  }))
  const suites = list(comparison.suites).map(object).map(row => {
    const id = uuid(row.suite_id)
    const domain = identity(row.domain)
    const rule = object(rules[domain ?? ''])
    const families = count(row.family_count, 1)
    const primary = count(row.primary_family_count)
    const refusalOnly = count(row.refusal_only_family_count)
    const validScope = primary != null && refusalOnly != null && primary + refusalOnly === families
    return {
      id, batch: uuid(row.batch_id), domain, revision: count(row.revision, 1),
      source: oneOf(row.source_dataset, ['qasper', 'tatqa']), synthetic: flag(row.synthetic_source),
      families, primary: validScope ? primary : null, refusalOnly: validScope ? refusalOnly : null,
      minimum: count(row.minimum_documents, 2), gain: rate(rule.minimum_gain),
      minimumObservation: rate(rule.minimum_evidence_observation_rate),
      left: id ? budgets.find(budget => budget.id === id)?.left ?? null : null,
    }
  })
  // The catalog checks family uniqueness across the entire selection. The
  // minimum applies once to the registered domain, never to individual suites.
  const groups = new Map<string, typeof suites>()
  const ids = new Set<string>()
  const duplicates = new Set<string>()
  suites.forEach((suite, index) => {
    const key = suite.domain ?? '?' + index
    if (!groups.has(key)) groups.set(key, [])
    groups.get(key)!.push(suite)
    if (suite.id && ids.has(suite.id)) duplicates.add(suite.id)
    if (suite.id) ids.add(suite.id)
  })
  const totals = Array.from(groups.values(), members => {
    const { domain, gain, minimumObservation } = members[0]
    const rule = object(rules[domain ?? ''])
    const complete = domain && members.every(row => row.id && !duplicates.has(row.id)
      && row.families != null && row.primary != null && row.refusalOnly != null)
    const registered = count(rule.minimum_documents, 2)
    const minimum = registered != null && registered <= 1_000_000 && members.every(row => row.minimum === registered)
      ? registered : null
    const families = complete ? count(members.reduce((sum, row) => sum + row.families!, 0), 1) : null
    const primary = families == null ? null : members.reduce((sum, row) => sum + row.primary!, 0)
    const refusalOnly = families == null ? null : members.reduce((sum, row) => sum + row.refusalOnly!, 0)
    return {
      domain, gain, minimumObservation, members, minimum, families, primary, refusalOnly,
      insufficient: minimum != null && primary != null && primary < minimum,
    }
  })
  // A single-batch creation request may omit plan_batches. Its frozen projection
  // must still identify the exact batch selected for every suite.
  const invalidSuites = !data || !suites.length || duplicates.size > 0 || totals.length !== Object.keys(rules).length
    || suites.some(row => !row.id || !row.batch || !row.source || row.synthetic == null)
    || totals.some(row => row.families == null || row.minimum == null || row.minimumObservation == null || row.gain == null
      || Object.keys(object(rules[row.domain ?? ''])).length !== 3 || (data === 'PUBLIC_HOLDOUT' && row.insufficient))
  return {
    digest: digest('registration_digest' in record ? record.registration_digest : record.preview_digest),
    startConflict: startConflicts.find(reason => reason === frozen.conflict),
    protocol, pair, treatment, controls, arms, suites, totals, supported, conflict: conflict || invalidSuites,
    allowedModels: list(policy.allowed_models).map(model),
    design, classification,
    runs: count(record.run_count), queries: count(record.queries), preparations: count(record.prepare_upper_bound),
    sharing: flag(comparison.share_index), concurrency: count(comparison.concurrency, 1),
    failure: oneOf(comparison.failure_policy, ['fail', 'unavailable']),
    data, bootstrapSeed, method,
    resamples: count(inference.resamples, 1), confidence: rate(inference.confidence_level),
    correction: oneOf(analysis.correction, ['holm']), metric: oneOf(analysis.primary_metric, ['answer_pass_rate']),
    scoring: oneOf(analysis.scoring_rubric, ['v1']),
  }
}

export type Execution = ReturnType<typeof projectExecution>
