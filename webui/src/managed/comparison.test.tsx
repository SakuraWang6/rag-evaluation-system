import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import fixtures from '../../../contracts/managed-progress-v1.json'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { projectExecution, visibleReason } from './comparison'
import { ExecutionComparison, OwnerPreview } from './ExecutionComparison'
import { ReviewActions } from './Governance'
import type { Preview, Registration, StudySnapshot } from './types'

const study = '10000000-0000-4000-8000-000000000024'
const suite = '20000000-0000-4000-8000-000000000024'
const batch = '30000000-0000-4000-8000-000000000024'
const pin = (char: string) => 'sha256:' + char.repeat(64)
const protocol = {
  version: 'native-context/1', pair: ['A', 'B'], treatment: 'adapter.context_policy',
  share_index: true,
  controls: ['release', 'cases', 'seed', 'repetitions', 'query', 'resources', 'generation', 'embedding', 'worker', 'index'],
  roles: {
    A: { role: 'baseline', adapter: 'lightrag', mode: 'mix', context: 'native', index: 'source', metering: 'native-mix/1' },
    B: { role: 'candidate', adapter: 'lightrag', mode: 'mix', context: 'protected_text_kg', index: 'mount', metering: 'native-mix/1' },
    C: { role: 'reference', adapter: 'lookup', mode: 'passage_lookup', index: 'fresh', metering: 'passage-search/2' },
    D: { role: 'reference', adapter: 'predictor', mode: 'direct_prediction', index: 'none', metering: 'prediction/1' },
  },
}
const arm = {
  code: 'A', role: 'baseline', adapter_id: 'lightrag', adapter_version: '0.8.1', system_id: 'paper-graph',
  system_version: '2.3.0', config_digest: pin('a'), system_digest: pin('c'), worker_identity_digest: pin('d'),
  comparison_digest: pin('e'), model_lock_digest: pin('f'), scorer_digest: pin('5'), deployment_digest: pin('6'),
  query_mode: 'mix', context_policy: 'native', generation_model: 'gateway/vendor/chat-model@rev-1',
  embedding_model: 'ollama/bge-m3:latest@v3', embedding_dimension: 1024, seed: 23, repetitions: 2,
  formal_latency: true, warmup_queries: 1, index: 'source', metering: 'native-mix/1',
  target_source_digest: pin('8'), answer_scorer_version: '1.6', temperature: 0.0, retrieval_candidate_k: 40,
  final_context_k: 16, max_context_tokens: 8192,
}
const comparison = {
  pair: protocol.pair, treatment: protocol.treatment, controls: protocol.controls,
  version: 'execution-comparison/1', protocol_version: protocol.version, bootstrap_seed: 17,
  share_index: true, concurrency: 1, failure_policy: 'fail',
  suites: [{ suite_id: suite, batch_id: batch, revision: 3, domain: 'papers',
    source_dataset: 'qasper', synthetic_source: true, family_count: 5,
    primary_family_count: 5, refusal_only_family_count: 0, minimum_documents: 20 }],
  arms: [arm, { ...arm, role: 'candidate', code: 'B', config_digest: pin('b'), index: 'mount',
    context_policy: 'protected_text_kg' }],
}
const analysis = {
  protocol, primary_metric: 'answer_pass_rate', scoring_rubric: 'v1', correction: 'holm',
  inference: {
    version: 'document-bootstrap/2', seed: 17, primary_test: 'hoeffding_guarded_bootstrap_greater',
    resamples: 2000, confidence_level: 0.95, data_kind: 'SYNTHETIC',
    domains: { papers: { minimum_documents: 20, minimum_gain: 0.03, minimum_evidence_observation_rate: 0.8 } },
  },
}
const common = {
  study_id: study, run_count: 10, queries: 100, prepare_upper_bound: 20,
  design_classification: 'EXPLORATORY', classification: 'EXPLORATORY', protocol,
  budgets: [{ suite_id: suite, batches_remaining: 0 }], arms: { A: pin('a'), B: pin('b') }, comparison, analysis,
}
const preview: Preview = { ...common, preview_digest: pin('0'), approval_status: 'UNREGISTERED', can_start: false }
const record: Registration = {
  ...common, registration_id: '40000000-0000-4000-8000-000000000024',
  registration_digest: pin('0'), decision: 'PENDING', domains: ['papers'],
}
function render(source: Preview | Registration) {
  return renderToStaticMarkup(<LocaleProvider>
    <ExecutionComparison plan={projectExecution(source)} />
  </LocaleProvider>)
}

function actions(value: Registration) {
  const session = { role: 'approver', subject_id: 'reviewer' } as const
  const review = { registration_id: value.registration_id, registered_by: 'owner', decision: value.decision,
    reports_available: value.decision === 'APPROVED' }
  const versions = [{ report_digest: pin('f'), frozen_at: '2026-07-15T10:00:00Z', classification: 'EXPLORATORY' }]
  return renderToStaticMarkup(<LocaleProvider>
    <ReviewActions record={value} review={review} versions={versions} session={session}
      conflict={projectExecution(value).conflict} done={() => { throw new Error('unexpected write') }} />
  </LocaleProvider>)
}

describe('execution eligibility before approval', () => {
  it('renders the frozen conflict in owner preview and review without exposing arbitrary details', () => {
    for (const source of [preview, record]) {
      const view = (conflict: unknown) => render({ ...source, comparison: { version: comparison.version, conflict } })
      expect(view('INVALID_INFERENCE_PLAN')).toContain('INVALID_INFERENCE_PLAN')
      expect(view('PROTOCOL_DRIFT')).toContain('registered protocol differs')
      expect(view('private-raw-value')).not.toContain('private-raw-value')
      expect(view('UNSUPPORTED_REGISTRATION')).not.toMatch(/ready for manual start|You can start/)
    }
  })

  it('shows the same frozen design and live exception downgrade to both roles', () => {
    const previewed = { ...preview, design_classification: 'CONFIRMATORY' }
    const pending = { ...record, design_classification: 'CONFIRMATORY', exception_digest: pin('9') }
    const html = render(previewed)
    expect(render(pending)).toBe(html)
    expect(html).toContain('Original design · Confirmatory')
    expect(html).toContain('Current classification · Exploratory')
    expect(html).toContain('as soon as it is submitted')
    expect(actions(pending)).toContain('<option value="approve">')
    expect(render(record)).not.toContain('as soon as it is submitted')
  })

  it.each(['design_classification', 'classification'] as const)('does not infer a missing %s', key => {
    const value = { ...record, [key]: undefined }
    expect(render(value)).toContain(key === 'classification'
      ? 'Current classification · Not recorded' : 'Original design · Not recorded')
    expect(projectExecution(value).conflict).toBe(true)
  })

  it.each([
    { protocol: undefined }, { protocol: { ...protocol, version: 'native-context/0' } },
    { protocol: { ...protocol, roles: undefined } },
    { analysis: { ...analysis, protocol: { ...protocol, roles: { A: protocol.roles.A } } } },
    { analysis: { ...analysis, protocol: undefined } }, { analysis: { ...analysis, inference: undefined } },
    { analysis: { ...analysis, inference: { ...analysis.inference, version: 'document-bootstrap/1',
      primary_test: 'centered_bootstrap_greater' } } },
    { analysis: { ...analysis, inference: { ...analysis.inference, primary_test: 'centered_bootstrap_greater' } } },
    { comparison: { ...comparison, protocol_version: undefined } },
    { comparison: { ...comparison, conflict: 'UNSUPPORTED_REGISTRATION' } },
    { comparison: { ...comparison, suites: [] } },
    { comparison: { ...comparison, suites: [{ ...comparison.suites[0], batch_id: undefined }] } },
    { comparison: { ...comparison, suites: [{ ...comparison.suites[0], batch_id: 'invalid' }] } },
    { comparison: { ...comparison, suites: [{ ...comparison.suites[0], source_dataset: undefined }] } },
    { comparison: { ...comparison, suites: [{ ...comparison.suites[0], synthetic_source: null }] } },
    { classification: 'CONFIRMATORY' }, { classification: 'future' },
    { classification: 'CONFIRMATORY', design_classification: 'CONFIRMATORY', exception_digest: pin('9') },
  ])('keeps rejection available for an ineligible registration without enabling a new approval', change => {
    const invalid = { ...record, ...change }
    expect(projectExecution(invalid).conflict).toBe(true)
    expect(actions(invalid)).toContain('<option value="approve" disabled=""')
    expect(actions(invalid)).toContain('<option value="reject" selected=""')
    expect(actions({ ...invalid, decision: 'APPROVED' })).toBe('')
  })
})

describe('frozen study comparison', () => {
  const second = '30000000-0000-4000-8000-000000000025'
  const third = '30000000-0000-4000-8000-000000000026'
  const left = { ...comparison.suites[0], family_count: 2, primary_family_count: 2, minimum_documents: 4 }
  const right = { ...left, suite_id: second, batch_id: second }
  const finance = { ...left, suite_id: third, batch_id: third, domain: 'finance', source_dataset: 'tatqa',
    minimum_documents: 3, family_count: 5, primary_family_count: 5 }
  const multiple = {
    ...record, comparison: { ...comparison, suites: [left, finance, right] },
    budgets: [...common.budgets, { suite_id: second, batches_remaining: 1 }, { suite_id: third, batches_remaining: 3 }],
    analysis: { ...analysis, inference: { ...analysis.inference, domains: {
      papers: { ...analysis.inference.domains.papers, minimum_documents: 4 },
      finance: { ...analysis.inference.domains.papers, minimum_documents: 3 },
    } } },
  }

  it('applies each domain minimum once, keeps per-suite contributions and never adds their quotas', () => {
    expect(projectExecution(multiple).totals).toMatchObject([
      { domain: 'papers', families: 4, minimum: 4, members: [{ families: 2, left: 0 }, { families: 2, left: 1 }] },
      { domain: 'finance', families: 5, minimum: 3, members: [{ families: 5, left: 3 }] },
    ])
    const html = render(multiple)
    expect(html.match(/4 \/ 4/g)).toHaveLength(1)
    expect(html).not.toContain('2 / 4')
    expect(html).toContain('5 / 3')
    expect(html.match(/Suite families · 2/g)).toHaveLength(2)
    expect(render(preview)).not.toContain('Suite families')
  })

  it.each([{ family_count: null }, { family_count: -1 }, { family_count: Number.MAX_SAFE_INTEGER },
    { primary_family_count: null }, { primary_family_count: -1 }, { primary_family_count: 0.5 },
    { refusal_only_family_count: undefined }, { refusal_only_family_count: -1 }, { refusal_only_family_count: 2 },
    { suite_id: suite }, { suite_id: null }])('does not invent a total from incomplete or duplicate inputs', invalid => {
    const plan = projectExecution({ ...multiple, comparison: { ...comparison, suites: [left, { ...right, ...invalid }] } })
    expect(plan.totals[0]).toMatchObject({ families: null, primary: null, refusalOnly: null, minimum: 4 })
    expect(plan.conflict).toBe(true)
  })

  it.each([8, 9, 64])('checks only eligible families against the minimum for a %i-family domain', total => {
    const suites = [
      { ...left, minimum_documents: 8, family_count: total - 1, primary_family_count: total - 1 },
      { ...right, minimum_documents: 8, family_count: 1, primary_family_count: 0, refusal_only_family_count: 1 },
      finance,
    ].map(row => ({ ...row, synthetic_source: false }))
    const inference = multiple.analysis.inference
    const input = { ...multiple, comparison: { ...comparison, suites }, analysis: { ...analysis, inference: {
      ...inference, data_kind: 'PUBLIC_HOLDOUT', domains: { ...inference.domains,
        papers: { ...inference.domains.papers, minimum_documents: 8 } },
    } } }
    const plan = projectExecution(input)
    expect(plan.totals[0]).toMatchObject({
      families: total, primary: total - 1, refusalOnly: 1, insufficient: total === 8, minimumObservation: 0.8,
    })
    expect(plan.conflict).toBe(total === 8)
    expect(actions(input).includes('<option value="approve" disabled=""')).toBe(total === 8)
    const html = render(input)
    expect(html).toContain((total - 1) + ' / 8')
    expect(html).toContain('Total ' + total + ' · Refusal only 1')
    expect(html).toContain('Minimum evidence observation rate')
    expect(html).toContain('80%')
    expect(html).not.toMatch(/Coverage threshold|Evidence coverage/)
  })

  it('keeps a refusal-only synthetic rehearsal reviewable without claiming it meets the minimum', () => {
    const suite = { ...comparison.suites[0], primary_family_count: 0, refusal_only_family_count: 5 }
    const input = { ...record, comparison: { ...comparison, suites: [suite] } }
    expect(projectExecution(input).conflict).toBe(false)
    expect(render(input)).toContain('0 / 20')
    expect(render(input)).toContain('Below domain minimum')
    expect(actions(input)).toContain('<option value="approve">')
  })

  it('requires the registered observation rate for new approvals and rejects ambiguous legacy rules', () => {
    const current = analysis.inference.domains.papers
    const old = { minimum_documents: 20, minimum_gain: 0.03, evidence_coverage: 0.8 }
    for (const papers of [old, { ...current, ...old }, { ...current, minimum_evidence_observation_rate: -1 },
      { ...current, minimum_evidence_observation_rate: 1.1 }, { ...current, minimum_evidence_observation_rate: null }]) {
      const value = { ...record, analysis: { ...analysis, inference: { ...analysis.inference, domains: { papers } } } }
      expect(projectExecution(value).conflict).toBe(true)
      expect(actions(value)).toContain('<option value="approve" disabled=""')
    }
  })

  it('does not display a contradictory domain minimum', () => {
    const suites = [left, { ...right, minimum_documents: 6 }]
    const value = { ...multiple, comparison: { ...comparison, suites } }
    expect(projectExecution(value).totals[0]).toMatchObject({ families: 4, minimum: null })
    expect(render(value)).toContain('4 / Not recorded')
  })

  it('projects identical pins, concrete controls, execution and bootstrap seeds for the owner and approver', () => {
    const html = render(preview)
    expect(html).toEqual(render(record))
    expect(projectExecution(record)).toMatchObject({
      conflict: false, runs: 10, queries: 100, preparations: 20, bootstrapSeed: 17, suites: [{ left: 0 }],
    })
    for (const value of [pin('0'), pin('5'), pin('6'), 'native-context/1', 'adapter.context_policy', 'native',
      'protected_text_kg', 'Execution seed', 'Bootstrap seed', '23', '17', 'Repetitions', '2.3.0',
      arm.embedding_model, arm.generation_model, batch, suite, '5 / 20', 'qasper', 'document-bootstrap/2',
      'Temperature', 'Answer scorer version', '1.6', pin('8'), '8192', 'r − 1', 'Synthetic']) {
      expect(html).toContain(value)
    }
    expect(html).not.toContain('role="alert"')
  })

  it.each([
    ['en-US', 'Retrieval candidate limit', 'Final context item limit', 'Context token budget'],
    ['zh-CN', '检索候选条数上限', '最终上下文条数上限', '上下文 token 预算'],
  ])('displays the worker query limits independently of metrics at rank 1 in %s', (locale, candidates, contexts, tokens) => {
    const rows = comparison.arms.map(row => ({ ...row, candidate_cutoff: 5, ranked_cutoff: 1, context_budget: 100 }))
    vi.stubGlobal('navigator', { languages: [locale] })
    try {
      for (const source of [preview, record]) {
        const value = { ...source, comparison: { ...comparison, arms: rows } }
        expect(projectExecution(value).conflict).toBe(false)
        const text = render(value).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ')
        expect(text).toContain(candidates + ' 40 40')
        expect(text).toContain(contexts + ' 16 16')
        expect(text).toContain(tokens + ' 8192 8192')
        expect(text).not.toMatch(/Ranking limit|排序数量上限/)
      }
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('does not infer query limits from legacy metric cutoffs', () => {
    const previous = { ...arm, candidate_cutoff: 40, ranked_cutoff: 1, context_budget: 8192,
      retrieval_candidate_k: undefined, final_context_k: undefined, max_context_tokens: undefined }
    const value = { ...record, comparison: { ...comparison, arms: [previous, comparison.arms[1]] } }
    const plan = projectExecution(value)
    expect(plan.arms[0]).toMatchObject({ retrieval_candidate_k: null, final_context_k: null, max_context_tokens: null })
    expect(plan.conflict).toBe(true)
    expect(actions(value)).toContain('<option value="reject" selected=""')
  })

  it('allows all candidates into the final context but never more than were retrieved', () => {
    const value = (limit: number) => ({ ...record,
      comparison: { ...comparison, arms: comparison.arms.map(row => ({ ...row, final_context_k: limit })) } })
    expect(projectExecution(value(40)).conflict).toBe(false)
    const exceeded = value(41)
    expect(projectExecution(exceeded).arms[0].final_context_k).toBeNull()
    expect(projectExecution(exceeded).conflict).toBe(true)
    expect(actions(exceeded)).toContain('<option value="approve" disabled=""')
    expect(actions(exceeded)).toContain('<option value="reject" selected=""')
  })

  it.each(['retrieval_candidate_k', 'final_context_k', 'max_context_tokens'] as const)(
    'requires a positive signed 32-bit worker limit and equal values in the primary pair for %s', key => {
      const read = (value: unknown) => projectExecution({ ...record,
        comparison: { ...comparison, arms: comparison.arms.map(row => ({ ...row, [key]: value })) } })
      for (const invalid of [undefined, null, 0, -1, 0.5, '1', 2_147_483_648]) {
        expect(read(invalid).arms[0][key]).toBeNull()
        expect(read(invalid).conflict).toBe(true)
      }
      const changed = { ...arm, [key]: arm[key] + 1 }
      expect(read(changed[key]).conflict).toBe(false)
      expect(projectExecution({ ...record,
        comparison: { ...comparison, arms: [changed, comparison.arms[1]] } }).conflict).toBe(true)
    })

  it('makes swapped target versions identifiable and keeps the full build suffix', () => {
    const pair = ['baseline', 'candidate']
    const retrieval = { adapter: 'retrieval-fixture', mode: 'hybrid', index: 'fresh', metering: 'hybrid/1' }
    const hybrid = {
      version: 'hybrid-version/1', treatment: 'system.system_config_digest', pair, share_index: false,
      controls: ['release', 'cases', 'seed', 'repetitions', 'query', 'resources', 'generation', 'embedding', 'profile', 'adapter_config'],
      roles: {
        baseline: { ...retrieval, role: 'baseline' },
        candidate: { ...retrieval, role: 'candidate' },
      },
    }
    const first = '0.1.0+src.' + '6'.repeat(64)
    const last = '0.1.0+src.' + '7'.repeat(64)
    const value = (versions: string[]) => ({
      ...preview, protocol: hybrid, arms: { baseline: pin('a'), candidate: pin('b') },
      analysis: { ...analysis, protocol: hybrid },
      comparison: {
        ...comparison, pair, protocol_version: hybrid.version, treatment: hybrid.treatment, controls: hybrid.controls,
        share_index: false, arms: comparison.arms.map((item, i) => ({
          ...item, code: pair[i], system_version: versions[i], adapter_id: retrieval.adapter, index: retrieval.index,
          context_policy: null, query_mode: retrieval.mode, metering: retrieval.metering,
        })),
      },
    })
    const before = render(value([first, last]))
    const after = render(value([last, first]))
    expect(before).toContain('system.system_config_digest')
    expect(before).toContain(first)
    expect(after).toContain(last)
    expect(before.indexOf(first)).toBeLessThan(before.indexOf(last))
    expect(after.indexOf(last)).toBeLessThan(after.indexOf(first))
    expect(before).not.toContain('role="alert"')
  })

  it('discovers reference modes and meters from the declared roles without copying raw protocol data', () => {
    const reference = (code: 'C' | 'D', config: string) => {
      const role = protocol.roles[code]
      return { ...arm, code, config_digest: config, role: role.role, adapter_id: role.adapter, final_context_k: 10,
        query_mode: role.mode, context_policy: null, index: role.index, metering: role.metering }
    }
    const extra = { ...protocol, roles: { ...protocol.roles, C: { ...protocol.roles.C, notes: 'unpublished-note' } } }
    const value = { ...record, protocol: extra, arms: { ...record.arms, C: pin('c'), D: pin('d') },
      comparison: { ...comparison, arms: [...comparison.arms, reference('C', pin('c')), reference('D', pin('d'))] } }
    const plan = projectExecution(value)
    expect(plan.conflict).toBe(false)
    const html = render(value)
    for (const role of [protocol.roles.C, protocol.roles.D]) {
      expect(html).toContain(role.mode)
      expect(html).toContain(role.metering)
    }
    expect(html).not.toContain('unpublished-note')
    expect(JSON.stringify(plan)).not.toContain('unpublished-note')

    const undeclared = { ...reference('C', pin('c')), context_policy: 'native' }
    const invalid = projectExecution({ ...record, arms: { ...record.arms, C: pin('c') },
      comparison: { ...comparison, arms: [...comparison.arms, undeclared] } })
    expect(invalid.conflict).toBe(true)
    expect(invalid.arms.find(row => row.code === 'C')?.context_policy).toBeNull()
  })

  it.each([
    { mode: 'untrusted_search' }, { index: 'mount' }, { role: 'reference' }, { context: 'protected_text_kg' },
    { adapter: 'different' }, { metering: 'different/1' },
  ])('requires both protocol snapshots to agree on every role binding', change => {
    const altered = { ...protocol, roles: { ...protocol.roles, A: { ...protocol.roles.A, ...change } } }
    const value = { ...record, protocol: altered }
    expect(projectExecution(value).conflict).toBe(true)
    expect(projectExecution(value).arms.some(item => item.code === 'A')).toBe(false)
    expect(actions(value)).toContain('<option value="reject" selected=""')
  })

  it.each(['sk-canary', 'token_x', 'authorization', 'eyJhbGc.eyJu.xyz', '/private/tmp', 'a'.repeat(65)])(
    'rejects unsafe role fields even when both protocol snapshots include them', unsafe => {
      for (const field of ['mode', 'metering']) {
        const role = { ...protocol.roles.A, [field]: field === 'mode' ? unsafe : unsafe + '/1' }
        const altered = { ...protocol, roles: { ...protocol.roles, A: role } }
        const observed = { ...arm, query_mode: role.mode, metering: role.metering }
        const value = { ...record, protocol: altered, analysis: { ...analysis, protocol: altered },
          comparison: { ...comparison, arms: [observed, comparison.arms[1]] } }
        expect(projectExecution(value).conflict).toBe(true)
        expect(render(value)).not.toContain(unsafe)
      }
    })

  it.each([
    { bootstrap_seed: 23 }, { treatment: 'system.system_config_digest' }, { pair: ['B', 'A'] },
    { controls: ['cases'] }, { version: 'future' }, { arms: [arm, arm] }, { arms: null },
    { arms: [{ ...arm, seed: 35 }, comparison.arms[1]] },
    { arms: [{ ...arm, query_mode: protocol.roles.C.mode }, comparison.arms[1]] },
    { arms: [{ ...arm, context_policy: protocol.roles.B.context }, comparison.arms[1]] },
    { arms: [{ ...arm, index: protocol.roles.B.index }, comparison.arms[1]] },
    { arms: [{ ...arm, metering: protocol.roles.C.metering }, comparison.arms[1]] },
    { arms: [{ ...arm, config_digest: pin('b') }, comparison.arms[1]] },
  ])('marks inconsistent projections without mixing identities', change => {
    const value = { ...record, comparison: { ...comparison, ...change } }
    expect(projectExecution(value).conflict).toBe(true)
    expect(render(value)).toContain('role="alert"')
  })

  it('labels missing observations without fabricating bindings for unsupported registrations', () => {
    const value = { ...arm, system_version: null, adapter_version: null, generation_model: null, scorer_digest: null }
    const partial = { ...record, comparison: { ...comparison, arms: [value, comparison.arms[1]] } }
    expect(render(partial)).toContain('Not recorded')
    expect(projectExecution(partial).conflict).toBe(false)
    const legacy = { ...record, comparison: undefined, run_count: undefined,
      execution_policy: { allowed_models: [arm.generation_model] } }
    expect(projectExecution(legacy)).toMatchObject({ conflict: true, supported: false, arms: [], protocol: null })
    expect(render(legacy)).toContain('Approval is unavailable')
    expect(render(legacy)).not.toContain(pin('a'))
    expect(render(legacy)).not.toContain(arm.generation_model)
  })

  it('never renders raw payloads, nested identifiers, private paths, secrets or invalid numbers', () => {
    const privateFields = { question: 'sealed-question', gold: 'my-gold', plans: [{ member_id: 'leaked-member' }] }
    const sensitive = {
      ...arm, ...privateFields, adapter_version: { value: 'private-value' }, system_id: '/home/private',
      generation_model: 'gateway/sk-private@v1', embedding_model: 'my/token@key', system_version: '../release',
      worker_identity_digest: 'secret-value', seed: 'bad-number', warmup_queries: NaN,
    }
    const input = {
      ...record, ...privateFields, execution_policy: { ...privateFields, allowed_models: ['sk-private'] },
      comparison: { ...comparison, ...privateFields, arms: [sensitive, comparison.arms[1]] },
      analysis: { ...analysis, ...privateFields },
    }
    expect(projectExecution(input).conflict).toBe(true)
    for (const output of [render(input), JSON.stringify(projectExecution(input))]) {
      expect(output).not.toMatch(/private|my-gold|sealed-question|leaked-member|token@key|secret-value|bad-number|\.\.\/release|NaN/)
    }
  })

  it.each(['eyJhbGc.eyJu.xyz', 'authorization', 'github_pat_hidden', 'AKIA1234567890ABCDEF'])(
    'uses the same credential filter on names, model bindings and permitted models', credential => {
      const name = 'mock/' + credential + '@r1'
      const invalid = { ...arm, system_id: credential, adapter_version: credential, generation_model: name }
      const value = { ...record, comparison: { ...comparison, arms: [invalid, comparison.arms[1]] },
        execution_policy: { allowed_models: [name] } }
      const plan = projectExecution(value)
      expect(plan.conflict).toBe(true)
      expect(plan.arms[0]).toMatchObject({ system_id: null, adapter_version: null, generation_model: null })
      expect(plan.allowedModels).toEqual([null])
      expect(render(value)).not.toContain(credential)
      expect(visibleReason('Check ' + credential)).toBeNull()
    })

  it('renders no preview or control for a shared study', () => {
    expect(renderToStaticMarkup(<LocaleProvider>
      <OwnerPreview study={{ study_id: study, owned: false }} progress={fixtures.awaitingApproval as StudySnapshot} />
    </LocaleProvider>)).toBe('')
  })
})

it('hides sensitive free-text exception reasons from old responses', () => {
  for (const text of [
    'Check /private/tmp/receipt', 'old C:\\Users\\person\\secret', 'see https://private/file',
    'old ../credentials', 'API key: hidden', '密钥为 123', '失效口令', 'Auth: Bearer xyz',
    'token=leaked', 'KEY: sk-abc', '权限 ghp_01234', 'github_pat_xyz', 'xoxb-canary',
    'AKIA1234567890ABCDEF', 'eyJhbGc.eyJu.xyz', '文件：/private/tmp/foo', 'ａｐｉ　ｋｅｙ', null, { note: 'private' },
  ]) expect(visibleReason(text)).toBeNull()
  const reason = 'Risk-based A/B repeat requested after the first run was interrupted.'
  expect(visibleReason(reason)).toBe(reason)
})
