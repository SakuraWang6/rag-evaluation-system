// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import App from '../App'
import { api } from '../api'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { localeStorageKey } from '../i18n'
import type {
  ArtifactCaseIndexViewV2, ArtifactCaseViewV2, CaseReviewOverlay, LLMConfigRevision,
  RunReviewSummary, SemanticReviewBatchStatus,
} from '../types'

const run = 'run-a'
const cases = [
  { case_id: 'capital', repetition: 1, question: '首都' },
  { case_id: 'city', repetition: 1, question: '城市' },
  { case_id: 'capital', repetition: 2, question: '首都' },
]
const rule = { status: 'needs_review', value: null, reason: null } as const
const digest = (id: string, repetition: number) => id + '-' + repetition
const history = (verdict: string) => ({
  revision: 1, source: 'llm', verdict, note: '已核对', reviewer: 'test', created_at: '2026-01-01',
})
type State = SemanticReviewBatchStatus['state']
function batch(state: State = 'not_started', processed = 0, errors = 0) {
  return {
    batch_id: state === 'not_started' ? null : 37,
    state, processed_count: processed, candidate_count: state === 'not_started' ? 0 : cases.length,
    error_count: errors, cancel_requested: state === 'cancelled', completed_at: null, started_at: null,
  }
}
let correctness: ReturnType<typeof batch>
let support: ReturnType<typeof batch>
let unavailable: CaseReviewOverlay['answer_support']['unavailable_reason']
let verdicts: Record<string, string>
let root: Root
let element: HTMLElement

function overlay(runId: string, id: string, repetition: number) {
  const decision = verdicts[runId + '/' + digest(id, repetition)]
  const status = {
    reviewable: true, semantic_reviewable: true, unavailable_reason: null,
    effective_verdict: decision || rule.status, effective_source: decision ? 'llm' : 'rule',
    review_revision: decision ? 1 : null, review: { history: decision ? [history(decision)] : [] },
  }
  return {
    schema_version: 'case-review-overlay/3', run_id: runId, case_id: id, repetition,
    artifact_case_digest: digest(id, repetition),
    answer_correctness: { ...status, batch_status: correctness },
    answer_support: {
      ...status, reviewable: !unavailable, semantic_reviewable: !unavailable, unavailable_reason: unavailable,
      effective_verdict: 'not_reviewed', effective_source: 'none', review_revision: null,
      review: { history: unavailable ? [history('supported')] : [] }, batch_status: support,
    },
  } as CaseReviewOverlay
}

function summary(runId: string) {
  const rows = cases.map(item => overlay(runId, item.case_id, item.repetition))
  const axis = (name: 'answer_correctness' | 'answer_support') => ({
    batch_status: rows[0][name].batch_status,
    counts: { correct: rows.filter(item => item[name].effective_verdict === 'correct').length },
    cases: rows.map(row => ({ ...row[name], case_id: row.case_id, repetition: row.repetition, artifact_case_digest: row.artifact_case_digest })),
  })
  return {
    schema_version: 'run-review-summary/3', run_id: runId, raw_artifact_metrics_immutable: true,
    correctness: axis('answer_correctness'),
    answer_support: { ...axis('answer_support'), coverage: { eligible: 2, judged: 1, supported_rate: 1, unavailable_reasons: { context_empty: 1 } } },
  } as RunReviewSummary
}

const mount = () => act(async () => { root.render(<LocaleProvider><App /></LocaleProvider>) })
const tick = (ms = 1500) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
const click = (button: HTMLElement) => act(async () => { button.click() })
const buttons = () => [...element.querySelectorAll<HTMLButtonElement>('.case-index button')]
const index = () => buttons().map(item => item.querySelector<HTMLElement>('[data-status]')?.dataset.status)
const button = (label: string) => [...element.querySelectorAll('button')].find(el => el.textContent === label)!
const refresh = () => click(element.querySelector('[aria-label="刷新数据"]')!)
const switchPage = (hash: string) => act(async () => {
  window.history.replaceState(null, '', hash)
  window.dispatchEvent(new HashChangeEvent('hashchange'))
})
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

function stubCatalog(post?: (url: string) => Promise<Response>) {
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    if (post && init?.method === 'POST') return post(String(input))
    const path = new URL(String(input)).pathname
    if (path === '/api/v1/health') return Response.json({ status: 'ok', producer: 'test', schema_version: 1 })
    if (path === '/api/v1/product/formal-datasets') return Response.json({ releases: [] })
    if (path === '/api/v1/jobs') return Response.json({ items: [], next_cursor: null })
    if (path === '/api/v1/runs') return Response.json({
      items: [run, 'run-b'].map(run_id => ({
        run_id, state: 'completed', created_at: '2026-01-01', started_at: null, experiment_id: run_id,
      })),
      next_cursor: null,
    })
    if (['/api/v1/jobs/active', '/api/v1/experiments', '/api/v1/systems'].includes(path)) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.useFakeTimers()
  localStorage.setItem(localeStorageKey, 'zh-CN')
  window.history.replaceState(null, '', '#/cases?run=' + run)
  element = document.createElement('div')
  document.body.appendChild(element)
  root = createRoot(element)
  correctness = batch()
  support = batch()
  unavailable = null
  verdicts = {}
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  stubCatalog()
  vi.spyOn(api, 'llmConfig').mockResolvedValue({
    bindings: [{ stage: 'review_assist', enabled: true, provider_id: 'local' }],
    providers: [{ enabled: true, health_status: 'healthy', kind: 'ollama', review_transport: 'local', provider_id: 'local', model: 'fixture' }],
  } as LLMConfigRevision)
  vi.spyOn(api, 'caseIndex').mockImplementation(async run_id => ({
    run_id, cases: cases.map(item => ({ ...item, status: 'completed', answer_judgment: rule })),
  }) as ArtifactCaseIndexViewV2)
  vi.spyOn(api, 'case').mockImplementation(async (run_id, case_id, repetition) => ({
    run_id, availability: 'available', schema_version: '2.0', reason: null, artifact_contract_version: '2.0',
    verification: { valid: true, missing: [], unexpected: [], mismatched: [] },
    artifact_case: {
      case_id, repetition, case_digest: digest(case_id, repetition), seed: 1, status: 'completed', schema_version: '2.0',
      benchmark_case: {
        case_id, case_revision_id: 'c1', target_id: 't1', language: 'zh', source_object_ids: [],
        question: run_id + '/' + digest(case_id, repetition),
        gold: {
          case_id, case_revision_id: 'c1', gold_id: 'g', gold_revision_id: 'g1', source_identity: {},
          answer: { kind: 'text', canonical: '北京', accepted_values: [], locale: 'zh', unit: null, tolerance: null },
          evidence: [], mses_paths: [], dependencies: [], negative_scope_object_ids: [], negative_rationale: null,
        },
      },
      answer_judgment: rule, evidence_judgment: { status: 'unavailable', value: null, reason: null }, trace_validation: { status: 'unobserved', reason: null },
      adapter_result: null, error: null,
      evaluation: {
        scorer_id: 'scorer', scorer_version: '1', scorer_digest: 'digest', trace_digest: null, gold_revision_id: 'g1',
        metrics: [], localizations: [], pipeline_deltas: [], failure: null,
      },
    },
  }) satisfies ArtifactCaseViewV2)
  vi.spyOn(api, 'reviewProgress').mockImplementation(async run_id => ({
    run_id, revision: JSON.stringify([correctness, support, verdicts, unavailable]),
  }))
  vi.spyOn(api, 'caseReviews').mockImplementation(async (runId, id, repetition) => overlay(runId, id, repetition))
  vi.spyOn(api, 'runReviewSummary').mockImplementation(async runId => summary(runId))
})

afterEach(async () => {
  await act(async () => { root.unmount() })
  element.remove()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('case review synchronization', () => {
  it('reads an opaque progress baseline before any ledgers, then polls only progress while idle', async () => {
    const baseline = deferred<Awaited<ReturnType<typeof api.reviewProgress>>>()
    const initial = await api.reviewProgress(run)
    vi.mocked(api.reviewProgress).mockClear().mockReturnValueOnce(baseline.promise)
    await mount()
    expect(api.caseReviews).not.toHaveBeenCalled()
    expect(api.runReviewSummary).not.toHaveBeenCalled()
    await act(async () => baseline.resolve(initial))
    await tick(6000)
    expect(api.reviewProgress).toHaveBeenCalledTimes(5)
    expect(api.caseReviews).toHaveBeenCalledTimes(1)
    expect(api.runReviewSummary).toHaveBeenCalledTimes(1)
    verdicts['run-a/city-1'] = 'correct'
    await tick()
    expect(index()[1]).toBe('correct')
    expect(api.caseReviews).toHaveBeenCalledTimes(2)
    expect(api.runReviewSummary).toHaveBeenCalledTimes(2)
  })

  it('catches a batch committed just as the initial summary is being read', async () => {
    const pending = deferred<RunReviewSummary>()
    const stale = summary(run)
    vi.mocked(api.runReviewSummary).mockReturnValueOnce(pending.promise)
    await mount()
    verdicts['run-a/city-1'] = 'correct'
    correctness = batch('completed', 3)
    await act(async () => pending.resolve(stale))
    await tick()
    expect(index()[1]).toBe('correct')
    expect(api.runReviewSummary).toHaveBeenCalledTimes(2)
  })

  it('recovers after an initial index failure and rereads a failed detail without resetting selection', async () => {
    vi.mocked(api.caseIndex).mockRejectedValueOnce(new Error('index timeout'))
    await mount()
    expect(element.textContent).toContain('index timeout')
    await refresh()
    expect(buttons()).toHaveLength(3)
    vi.mocked(api.case).mockRejectedValueOnce(new Error('detail timeout'))
    await click(buttons()[2])
    expect(element.textContent).toContain('detail timeout')
    verdicts['run-a/city-1'] = 'correct'
    await refresh()
    expect(element.textContent).not.toContain('timeout')
    expect(index()[1]).toBe('correct')
    expect(element.querySelector('.question-block h2')?.textContent).toBe('run-a/capital-2')
  })

  it('rejects rows for a different Artifact digest even when the summary revision is higher', async () => {
    vi.mocked(api.runReviewSummary).mockImplementation(runId => {
      const stale = summary(runId)
      Object.assign(stale.correctness.cases[0], {
        artifact_case_digest: 'other', effective_verdict: 'correct', review_revision: 100, effective_source: 'llm',
      })
      return Promise.resolve(stale)
    })
    await mount()
    await tick(4500)
    expect(index()[0]).toBe('needs_review')
    expect(element.textContent).toContain('复核汇总暂时无法更新')
  })

  it('recovers independently from wrong overlay and summary digests when the progress token is unchanged', async () => {
    verdicts['run-a/capital-1'] = 'correct'
    const stale = summary(run)
    stale.correctness.cases[0].artifact_case_digest = 'stale'
    stale.answer_support.cases[0].artifact_case_digest = 'stale'
    vi.mocked(api.runReviewSummary).mockResolvedValueOnce(stale)
    vi.mocked(api.caseReviews).mockResolvedValueOnce({ ...overlay(run, 'capital', 1), artifact_case_digest: 'stale' })
    await mount()
    expect(index()[0]).toBe('needs_review')
    expect(element.querySelector('.case-detail [data-status="correct"]')).toBeNull()
    await tick()
    expect(index()[0]).toBe('correct')
    expect(element.querySelector('.case-detail [data-status="correct"]')).toBeTruthy()
    await tick(4500)
    expect(api.caseReviews).toHaveBeenCalledTimes(2)
    expect(api.runReviewSummary).toHaveBeenCalledTimes(2)
  })

  it('does not treat an invalid progress response as a successful snapshot', async () => {
    vi.mocked(api.reviewProgress).mockResolvedValueOnce({ run_id: 'run-b', revision: 'wrong' })
      .mockRejectedValueOnce(new Error('temporarily offline'))
    await mount()
    expect(api.runReviewSummary).not.toHaveBeenCalled()
    await tick()
    expect(api.caseReviews).not.toHaveBeenCalled()
    verdicts['run-a/city-1'] = 'correct'
    await tick()
    expect(index()[1]).toBe('correct')
    expect(api.runReviewSummary).toHaveBeenCalledTimes(1)
  })

  it('updates the Run detail page after external batches without rereading immutable metrics', async () => {
    vi.spyOn(api, 'summary').mockResolvedValue({ run_id: run, availability: 'available' } as Awaited<ReturnType<typeof api.summary>>)
    window.history.replaceState(null, '', '#/runs?run=' + run)
    await mount()
    await tick(4500)
    expect(api.runReviewSummary).toHaveBeenCalledTimes(1)
    correctness = batch('running', 1)
    await tick()
    expect(element.querySelector('.run-effective-reviews')?.textContent).toContain('已处理 1/3')
    verdicts['run-a/capital-1'] = 'correct'
    correctness = batch('completed', 3)
    await tick()
    expect(element.querySelector('.run-effective-reviews')?.textContent).toContain('正确 1')
    expect(element.querySelector('.run-effective-reviews')?.textContent).toContain('已处理 3/3')
    expect(api.summary).toHaveBeenCalledTimes(1)
    expect(api.caseReviews).not.toHaveBeenCalled()
    expect(api.runReviewSummary).toHaveBeenCalledTimes(3)
  })

  it('discards an earlier aggregate response after a Run switch, even when HTTP ignores abort', async () => {
    vi.spyOn(api, 'summary').mockImplementation(async run_id => ({ run_id, availability: 'available' } as Awaited<ReturnType<typeof api.summary>>))
    window.history.replaceState(null, '', '#/runs?run=' + run)
    const delayed = deferred<RunReviewSummary>()
    vi.mocked(api.runReviewSummary).mockReturnValueOnce(delayed.promise)
    await mount()
    verdicts['run-b/capital-1'] = 'correct'
    await switchPage('#/runs?run=run-b')
    await act(async () => delayed.resolve(summary(run)))
    expect(element.querySelector('.run-effective-reviews')?.textContent).toContain('正确 1')
  })

  it('keeps the currently selected decision on same-run ABA selection changes', async () => {
    await mount()
    const delayed = deferred<CaseReviewOverlay>()
    const stale = overlay(run, 'capital', 1)
    vi.mocked(api.caseReviews).mockReturnValueOnce(delayed.promise)
    correctness = batch('running', 1)
    await tick()
    await click(buttons()[2])
    verdicts['run-a/capital-1'] = 'incorrect'
    await click(buttons()[0])
    await act(async () => delayed.resolve(stale))
    expect(index()[0]).toBe('incorrect')
    expect(element.querySelector('.case-detail [data-status="incorrect"]')).toBeTruthy()
  })

  it.each([true, false])('detects externally started reviews, including completions between polls (running observed %s)', async running => {
    await mount()
    expect(index()).toEqual(['needs_review', 'needs_review', 'needs_review'])
    const initial = vi.mocked(api.runReviewSummary).mock.calls.length
    await tick(4500)
    expect(api.runReviewSummary).toHaveBeenCalledTimes(initial)
    if (running) {
      correctness = batch('running')
      await tick()
      expect(element.textContent).toContain('运行中')
    }
    verdicts['run-a/capital-1'] = 'correct'
    verdicts['run-a/capital-2'] = 'incorrect'
    correctness = batch('completed', 3)
    await tick()
    expect(index()).toEqual(['correct', 'needs_review', 'incorrect'])
    expect(element.querySelector('.case-judgment-card--answer [data-status="needs_review"]')).toBeTruthy()
    expect(element.querySelector('.case-detail [data-status="correct"]')).toBeTruthy()
    expect(element.textContent).toContain('已处理 3/3')
    const calls = vi.mocked(api.runReviewSummary).mock.calls.length
    await tick(4500)
    expect(api.runReviewSummary).toHaveBeenCalledTimes(calls)
  })

  it('tracks progress on both axes, partial errors and cancellation without losing decisions', async () => {
    await mount()
    verdicts['run-a/city-1'] = 'incorrect'
    correctness = batch('running', 1)
    await tick()
    expect(index()[1]).toBe('incorrect')
    correctness = batch('completed_with_errors', 3, 2)
    await tick()
    expect(element.textContent).toContain('完成但有错误')
    const calls = vi.mocked(api.runReviewSummary).mock.calls.length
    support = batch('running', 1)
    await tick()
    support = batch('cancelled', 2)
    await tick()
    expect(api.runReviewSummary).toHaveBeenCalledTimes(calls + 2)
    expect(element.textContent).toContain('已取消')
    expect(index()).toEqual(['needs_review', 'incorrect', 'needs_review'])
  })

  it('toolbar refresh reloads the selected case and every outcome even without a batch transition', async () => {
    await mount()
    await click(buttons()[2])
    const calls = vi.mocked(api.runReviewSummary).mock.calls.length
    verdicts['run-a/capital-2'] = 'correct'
    verdicts['run-a/city-1'] = 'incorrect'
    await refresh()
    expect(api.runReviewSummary).toHaveBeenCalledTimes(calls + 1)
    expect(index()).toEqual(['needs_review', 'incorrect', 'correct'])
    expect(element.querySelector('.question-block h2')?.textContent).toBe('run-a/capital-2')
    expect(element.querySelector('.case-detail [data-status="correct"]')).toBeTruthy()
  })

  it('does not rescan a large summary just for viewing another case or repetition', async () => {
    await mount()
    await click(buttons()[1])
    await click(buttons()[2])
    await click(buttons()[0])
    expect(api.runReviewSummary).toHaveBeenCalledTimes(1)
    verdicts['run-a/capital-2'] = 'correct'
    await click(buttons()[2])
    expect(api.runReviewSummary).toHaveBeenCalledTimes(2)
    expect(index()[2]).toBe('correct')
  })

  it('recovers a failed summary without waiting for a second transition', async () => {
    await mount()
    vi.mocked(api.runReviewSummary).mockRejectedValueOnce(new Error('busy'))
    verdicts['run-a/city-1'] = 'correct'
    correctness = batch('completed', 3)
    await tick()
    expect(element.textContent).toContain('复核汇总暂时无法更新')
    await tick()
    expect(index()[1]).toBe('correct')
    expect(element.textContent).not.toContain('复核汇总暂时无法更新')
  })

  it('keeps at most one poll in flight and stops after unmount', async () => {
    await mount()
    const slow = deferred<RunReviewSummary>()
    vi.mocked(api.runReviewSummary).mockReturnValueOnce(slow.promise)
    correctness = batch('running', 1)
    await tick()
    const reads = vi.mocked(api.caseReviews).mock.calls.length
    await tick(6000)
    expect(api.caseReviews).toHaveBeenCalledTimes(reads)
    await switchPage('#/runs')
    await act(async () => slow.resolve(summary(run)))
    await tick(4500)
    expect(api.caseReviews).toHaveBeenCalledTimes(reads)
  })

  it('reconciles a changed revision on the selected answer even when the batch stays idle', async () => {
    await mount()
    verdicts['run-a/capital-1'] = 'correct'
    await tick()
    expect(index()[0]).toBe('correct')
    expect(api.runReviewSummary).toHaveBeenCalledTimes(2)
    expect(element.querySelector('.case-judgment-card--answer [data-status="needs_review"]')).toBeTruthy()
  })

  it('ignores slow overlay responses across case, repetition and Run switches', async () => {
    await mount()
    const slowCase = deferred<CaseReviewOverlay>()
    const slowRepetition = deferred<CaseReviewOverlay>()
    const slowRun = deferred<CaseReviewOverlay>()
    correctness = batch('running')
    vi.mocked(api.caseReviews).mockReturnValueOnce(slowCase.promise)
    await tick()
    await click(buttons()[1])
    correctness = batch('running', 1)
    vi.mocked(api.caseReviews).mockReturnValueOnce(slowRepetition.promise)
    await tick()
    await click(buttons()[2])
    correctness = batch('running', 2)
    vi.mocked(api.caseReviews).mockReturnValueOnce(slowRun.promise)
    await tick()
    verdicts['run-b/capital-1'] = 'correct'
    await switchPage('#/cases?run=run-b')
    await act(async () => {
      slowRun.resolve(overlay(run, 'capital', 2))
      slowRepetition.resolve(overlay(run, 'city', 1))
      slowCase.resolve(overlay(run, 'capital', 1))
    })
    expect(element.querySelector('.question-block h2')?.textContent).toBe('run-b/capital-1')
    expect(element.querySelector('.case-detail [data-status="correct"]')).toBeTruthy()
    expect(index()).toEqual(['correct', 'needs_review', 'needs_review'])
  })

  it('discards a slow summary after a newer refresh and after navigating to a different run', async () => {
    await mount()
    const delayed = deferred<RunReviewSummary>()
    const stale = summary(run)
    vi.mocked(api.runReviewSummary).mockReturnValueOnce(delayed.promise)
    await refresh()
    verdicts['run-a/capital-1'] = 'correct'
    await refresh()
    expect(index()[0]).toBe('correct')
    await act(async () => delayed.resolve(stale))
    expect(index()[0]).toBe('correct')
    const other = deferred<RunReviewSummary>()
    vi.mocked(api.runReviewSummary).mockReturnValueOnce(other.promise)
    await refresh()
    verdicts['run-b/city-1'] = 'incorrect'
    await switchPage('#/cases?run=run-b')
    await act(async () => other.resolve(summary(run)))
    expect(index()).toEqual(['needs_review', 'incorrect', 'needs_review'])
  })
})

describe('semantic batch submission', () => {
  it.each([
    [202, '已受理新的复核批次'],
    [200, '未启动新批次'],
    [409, '请确认运行已完成且结果可用'],
  ] as const)('explains HTTP %d on an explicit retry', async (status, message) => {
    correctness = batch('completed_with_errors', 3, 1)
    const post = vi.fn(async (_url: string) => Response.json(status === 409 ? { detail: 'conflict' } : batch('queued'), { status }))
    stubCatalog(post)
    await mount()
    await click(button('重试待定答案'))
    expect(post).toHaveBeenCalledTimes(1)
    expect(post.mock.calls[0][0]).toContain('/semantic-reviews/answer-correctness?retry_of=37')
    expect(element.textContent).toContain(message)
  })

  it('requires the ID from the failed or cancelled batch when retrying and omits it on first submission', async () => {
    support = batch('cancelled')
    support.batch_id = 91
    const post = vi.fn(async (_url: string) => Response.json(batch('queued'), { status: 202 }))
    stubCatalog(post)
    await mount()
    await click(button('重试待定依据'))
    await click(button('批量复核待定答案'))
    expect(post.mock.calls[0][0]).toContain('/semantic-reviews/answer-support?retry_of=91')
    expect(post.mock.calls[1][0]).toMatch(/\/semantic-reviews\/answer-correctness$/)
    support.batch_id = null
    await tick()
    expect(button('重试待定依据').disabled).toBe(true)
  })

  it('does not direct a delayed cancellation at a replacement batch', async () => {
    correctness = batch('running', 1)
    const pending = deferred<SemanticReviewBatchStatus>()
    vi.spyOn(api, 'cancelSemanticReview').mockReturnValueOnce(pending.promise)
    await mount()
    await click(button('取消 LLM 批量审核'))
    correctness = { ...batch('running', 2), batch_id: 38 }
    await tick()
    await act(async () => pending.resolve({ ...batch('cancelled', 1), batch_id: 37 } as SemanticReviewBatchStatus))
    expect(api.cancelSemanticReview).toHaveBeenCalledTimes(1)
    expect(api.cancelSemanticReview).toHaveBeenCalledWith(run, 'answer-correctness', 37)
    expect(element.textContent).toContain('已处理 2/3')
    expect(button('取消 LLM 批量审核').disabled).toBe(false)
  })

  it('disables a completed batch and updates the index after cancellation', async () => {
    correctness = batch('running', 1)
    support = batch('completed', 3)
    vi.spyOn(api, 'cancelSemanticReview').mockImplementation(async () => {
      correctness = batch('cancelled', 1)
      verdicts['run-a/city-1'] = 'correct'
      return correctness as SemanticReviewBatchStatus
    })
    await mount()
    expect(button('批量复核待定依据').disabled).toBe(true)
    await click(button('取消 LLM 批量审核'))
    expect(api.cancelSemanticReview).toHaveBeenCalledWith(run, 'answer-correctness', 37)
    expect(index()[1]).toBe('correct')
    expect(button('重试待定答案').disabled).toBe(false)
  })
})

describe('individual decisions', () => {
  it('routes each manual verdict to the displayed repetition and refreshes both views', async () => {
    const answer = vi.spyOn(api, 'reviewCase').mockImplementation(async (runId, id, repetition, payload) => {
      verdicts[runId + '/' + digest(id, repetition)] = payload.verdict
      return overlay(runId, id, repetition).answer_correctness.review
    })
    const support = vi.spyOn(api, 'reviewAnswerSupport').mockResolvedValue(overlay(run, 'capital', 2).answer_support.review)
    await mount()
    await click(buttons()[2])
    await click(button('人工确认正确'))
    expect(answer).toHaveBeenCalledWith(run, 'capital', 2, { reviewer: 'local-reviewer', note: '', verdict: 'correct' })
    expect(index()).toEqual(['needs_review', 'needs_review', 'correct'])
    await click(button('人工确认无依据'))
    expect(support).toHaveBeenCalledWith(run, 'capital', 2, { reviewer: 'local-reviewer', note: '', verdict: 'unsupported' })
  })

  it('blocks non-local Ollama on both model paths and keeps manual review available', async () => {
    const config = await api.llmConfig()
    config.providers[0].endpoint = 'https://remote.example.invalid'
    config.providers[0].review_transport = 'unavailable'
    await mount()
    for (const action of ['批量复核待定答案', '批量复核待定依据', '使用 LLM 语义复核', '使用 LLM 依据复核']) {
      expect(button(action).disabled).toBe(true)
    }
    expect(document.body.textContent).toContain('此端点不支持运行复核')
    expect(button('人工确认正确').disabled).toBe(false)
    expect(button('人工确认无依据').disabled).toBe(false)
  })

  it('keeps remote batches disabled and requests fresh consent for each remote single-case decision', async () => {
    const config = await api.llmConfig()
    config.providers[0].kind = 'openai_compatible'
    config.providers[0].review_transport = 'remote'
    const answer = vi.spyOn(api, 'semanticReviewCase').mockResolvedValue(overlay(run, 'capital', 1).answer_correctness.review)
    const support = vi.spyOn(api, 'semanticReviewAnswerSupport').mockResolvedValue(overlay(run, 'capital', 1).answer_support.review)
    await mount()
    expect(button('批量复核待定答案').disabled).toBe(true)
    expect(button('批量复核待定依据').disabled).toBe(true)
    vi.mocked(window.confirm).mockReturnValueOnce(false)
    await click(button('使用 LLM 语义复核'))
    expect(answer).not.toHaveBeenCalled()
    await click(button('使用 LLM 语义复核'))
    await click(button('使用 LLM 依据复核'))
    expect(window.confirm).toHaveBeenCalledTimes(3)
    expect(answer).toHaveBeenCalledWith(run, 'capital', 1, true)
    expect(support).toHaveBeenCalledWith(run, 'capital', 1, true)
  })
})

describe('support availability', () => {
  it.each([
    ['context_unobserved', '本次运行未记录最终上下文'],
    ['context_empty', '本次运行的最终上下文为空'],
    ['context_incomplete', '本次运行的最终上下文不完整'],
    ['context_content_missing', '最终上下文缺少可核验的正文'],
  ] as const)('explains %s without disabling correctness decisions or deleting history', async (reason, label) => {
    unavailable = reason
    await mount()
    expect(element.querySelector('.case-judgment-card--support')?.textContent).toContain(label)
    expect(element.querySelector('.case-judgment-card--support [data-status="unavailable"]')).toBeTruthy()
    expect(element.querySelector('.case-review-history [data-status="supported"]')).toBeTruthy()
    expect(element.textContent).toContain('仅供查阅')
    expect(button('人工确认正确').disabled).toBe(false)
    expect(button('人工确认有依据').disabled).toBe(true)
    expect(button('人工确认无依据').disabled).toBe(true)
    expect(button('使用 LLM 依据复核').disabled).toBe(true)
    expect(button('批量复核待定依据').disabled).toBe(true)
  })

  it('explains which answers count towards support and refreshes the run summary', async () => {
    vi.spyOn(api, 'summary').mockResolvedValue({ run_id: run, availability: 'available' } as Awaited<ReturnType<typeof api.summary>>)
    window.history.replaceState(null, '', '#/runs?run=' + run)
    await mount()
    expect(element.textContent).toContain('可复核 2 题次')
    expect(element.textContent).toContain('已判定 1 题次')
    expect(element.textContent).toContain('支持率 100%')
    expect(element.textContent).toContain('本次运行的最终上下文为空')
    vi.mocked(api.runReviewSummary).mockImplementationOnce(async () => {
      const fresh = summary(run)
      fresh.answer_support.coverage = { eligible: 0, judged: 0, supported_rate: null, unavailable_reasons: {} }
      return fresh
    })
    await refresh()
    expect(element.textContent).toContain('支持率 —')
    expect(element.textContent).not.toContain('支持率 0%')
  })
})
