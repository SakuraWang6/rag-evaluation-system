// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { localeStorageKey } from '../i18n'
import { LocaleProvider } from '../i18n/LocaleProvider'
import type { AuthoringDataset, AuthoringDiscoveryJob, AuthoringTarget } from '../types'
import { ProductDatasetsPage } from './DatasetsPage'

const date = '2026-12-01T00:00:00Z'
const workspace: AuthoringDataset = {
  authoring_dataset_id: 'orders', state: 'analyzed', created_at: date, updated_at: date,
  source: { original_filename: 'orders.docx', sha256: '1'.repeat(64), size_bytes: 1 },
  document_id: 'doc', canonical_digest: 'a'.repeat(64), analysis: {}, failure: null,
}
const target: AuthoringTarget = {
  target_id: 'order-number', capability: 'single_document_retrieval', source_object_ids: ['p1'],
  primary_object_ids: ['p1'], context_object_ids: [], retrieval_route: ['vector'],
  distractor_object_ids: [], confidence: 1, discovery_method: 'rule', flags: [], rationale: '',
  target_revision_digest: 'b'.repeat(64), assessment_result: 'PASS',
  admission_state: 'ADMITTED', generation_eligible: true, admission_assessments: [],
}
const active: AuthoringDiscoveryJob = {
  authoring_dataset_id: 'orders', job_id: 'discover-orders', state: 'running', phase: 'building_rule_targets',
  provider: 'ollama', seed: 0, remote_consent: false, cancel_requested: false, phase_detail: '',
  requested_at: date, started_at: date, completed_at: null, total_source_records: 1, model_source_records: 0,
  rule_target_count: 0, target_count: 0, error_code: null, error_detail: null,
}
const complete: AuthoringDiscoveryJob = {
  ...active, state: 'completed', phase: 'completed', completed_at: date, rule_target_count: 1, target_count: 1,
}
const candidate = {
  candidate_id: 'candidate-1', target_id: target.target_id, state: 'review_required', version: 1,
  question: '订单编号是什么？', source_object_ids: ['p1'], language: 'zh-CN', generation_method: 'manual',
  answer_evidence: { answer_kind: 'text', canonical_answer: '123', evidence: [{ source_object_id: 'p1' }] }, gates: [],
}
const replacement = {
  ...workspace, authoring_dataset_id: 'returns', state: 'uploaded', source: { ...workspace.source, original_filename: 'returns.docx' },
}

let mount: HTMLDivElement
let root: Root
beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  mount = document.createElement('div')
  root = createRoot(mount)
  localStorage.setItem(localeStorageKey, 'zh-CN')
})
afterEach(async () => {
  await act(async () => root.unmount())
  localStorage.clear()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

async function renderDataset(dataset = workspace) {
  await act(async () => root.render(<LocaleProvider><ProductDatasetsPage
    formalDatasets={{ releases: [] }} authoringDatasets={[dataset]}
    refresh={async () => {}} refreshAuthoring={async () => [dataset]}
    authoringReconciling={[]} authoringCatalogError="" authoringJobs={{}}
    observeAuthoringJobs={() => {}} setForegroundAuthoringDataset={() => {}}
  /></LocaleProvider>))
}

async function openDataset(dataset = workspace) {
  await renderDataset(dataset)
  await click('继续编辑')
}

async function click(label: string) {
  const button = Array.from(mount.querySelectorAll('button')).find(item => item.textContent.trim() === label)
  if (!button) throw new Error('Missing button ' + label)
  await act(async () => button.click())
}

async function replaceDocument() {
  const upload = mount.querySelector<HTMLInputElement>('input[type="file"]')
  if (!upload) throw new Error('Missing replacement input')
  Object.defineProperty(upload, 'files', { value: [new File(['docx'], 'returns.docx')] })
  await act(async () => { upload.dispatchEvent(new Event('change', { bubbles: true })) })
  expect(mount.textContent).toContain('returns.docx')
}

async function reopenWithCache(respond: typeof fetch) {
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/targets')) return Response.json([target])
    if (path.endsWith('/candidates') || path.endsWith('-jobs')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset({ ...workspace, state: 'targets_ready' })
  await reopen(respond)
}

async function reopen(respond: typeof fetch) {
  const close = mount.querySelector<HTMLButtonElement>('button[aria-label="关闭"]')
  if (!close) throw new Error('Missing close button')
  await act(async () => close.click())
  vi.stubGlobal('fetch', respond)
  await click('继续编辑')
}

it('keeps new discovery targets when reopening a cached workspace returns an older target list', async () => {
  let finish!: (response: Response) => void
  const delayed = new Promise<Response>(resolve => { finish = resolve })
  let submitted = false
  await reopenWithCache(async (input, init) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/discovery-jobs')) {
      if (init?.method === 'POST') {
        submitted = true
        return Response.json(active)
      }
      return Response.json(submitted ? [{ ...complete, target_count: 2 }] : [])
    }
    if (path.endsWith('/targets')) return submitted ? Response.json([target, { ...target, target_id: 'shipping-address' }]) : delayed
    if (path.endsWith('/candidates')) return Response.json([candidate])
    if (path.endsWith('-jobs')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  const targets = () => mount.querySelector('.source-discovery-controls')?.textContent
  expect(targets()).toContain('共保存 1 个题目目标')
  await click('规则发现 / 重新发现')
  expect(targets()).toContain('共保存 2 个题目目标')
  await act(async () => finish(Response.json([target])))
  expect(targets()).toContain('共保存 2 个题目目标')
  expect(mount.textContent).toContain('运行 LLM 审核建议')
  await reopen(async () => Response.json({ detail: 'Offline' }, { status: 503 }))
  expect(targets()).toContain('共保存 2 个题目目标')
})

it('keeps generated candidates when a cached workspace’s earlier candidate list arrives last', async () => {
  let finish!: (response: Response) => void
  const delayed = new Promise<Response>(resolve => { finish = resolve })
  let submitted = false
  const job = { authoring_dataset_id: 'orders', job_id: 'generate', requested_at: date, items: [] }
  await reopenWithCache(async (input, init) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/generation-jobs')) {
      if (init?.method === 'POST') {
        submitted = true
        return Response.json({ ...job, state: 'queued' })
      }
      return Response.json(submitted ? [{ ...job, state: 'completed' }] : [])
    }
    if (path.endsWith('/targets')) return Response.json([target, { ...target, target_id: 'shipping-address' }])
    if (path.endsWith('/candidates')) return submitted ? Response.json([candidate]) : delayed
    if (path.endsWith('-jobs')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await click('生成 1 条题目与答案')
  await act(async () => vi.advanceTimersByTimeAsync(850))
  expect(mount.textContent).toContain('运行 LLM 审核建议')
  await act(async () => finish(Response.json([])))
  expect(mount.textContent).toContain('运行 LLM 审核建议')
  expect(mount.textContent).toContain('共保存 2 个题目目标')
  await reopen(async () => Response.json({ detail: 'Offline' }, { status: 503 }))
  expect(mount.textContent).toContain('运行 LLM 审核建议')
})

it('discards both cached workspace lists after switching documents during the initial read', async () => {
  let finish!: (response: Response) => void
  const delayed = new Promise<Response>(resolve => { finish = resolve })
  await reopenWithCache(async (input, init) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/authoring/datasets') && init?.method === 'POST') return Response.json(replacement)
    if (path.endsWith('/targets')) return delayed
    if (path.endsWith('/candidates')) return Response.json([candidate])
    if (path.endsWith('-jobs')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await replaceDocument()
  await act(async () => finish(Response.json([target])))
  expect(mount.textContent).toContain('解析文档')
  expect(mount.querySelector('.target-admission-panel')).toBeNull()
  expect(mount.textContent).not.toContain('运行 LLM 审核建议')
})

it('keeps polling a new discovery after a slow initial analysis list arrives', async () => {
  let finish!: (response: Response) => void
  const initialAnalysis = new Promise<Response>(resolve => { finish = resolve })
  let submitted = false
  let done = false
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/analysis-jobs')) return initialAnalysis
    if (path.endsWith('/discovery-jobs')) {
      if (init?.method === 'POST') {
        submitted = true
        return Response.json({ ...active, state: 'queued', phase: 'queued' })
      }
      return Response.json(submitted ? [done ? complete : active] : [])
    }
    if (path.endsWith('/targets')) return Response.json(done ? [target] : [])
    if (path.endsWith('-jobs') || path.endsWith('/candidates')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset()
  await click('规则发现 / 重新发现')
  expect(mount.textContent).toContain('后台处理中')
  await act(async () => finish(Response.json([])))
  done = true
  await act(async () => vi.advanceTimersByTimeAsync(850))
  expect(mount.textContent).toContain('共保存 1 个题目目标')
  expect(mount.querySelector('.target-admission-panel')).not.toBeNull()
})

it('resumes an active discovery before an unrelated initialization request completes', async () => {
  let finish!: (response: Response) => void
  const analysisList = new Promise<Response>(resolve => { finish = resolve })
  let done = false
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/analysis-jobs')) return analysisList
    if (path.endsWith('/discovery-jobs')) return Response.json([done ? complete : active])
    if (path.endsWith('/targets')) return Response.json(done ? [target] : [])
    if (path.endsWith('-jobs') || path.endsWith('/candidates')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset()
  expect(mount.textContent).toContain('后台处理中')
  done = true
  await act(async () => vi.advanceTimersByTimeAsync(850))
  expect(mount.textContent).toContain('共保存 1 个题目目标')
  await act(async () => finish(Response.json([])))
  expect(mount.textContent).toContain('共保存 1 个题目目标')
})

it.each([
  { description: 'an empty list', jobs: [] },
  { description: 'only an earlier job', jobs: [{ ...complete, job_id: 'earlier', requested_at: '2026-11-30T23:58:00Z' }] },
])('continues polling a submitted job when its first poll has $description', async ({ jobs }) => {
  let done = false
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/discovery-jobs')) {
      if (init?.method === 'POST') return Response.json(active)
      return Response.json(done ? [complete] : jobs)
    }
    if (path.endsWith('/targets')) return Response.json(done ? [target] : [])
    if (path.endsWith('-jobs') || path.endsWith('/candidates')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset()
  await click('规则发现 / 重新发现')
  expect(mount.textContent).toContain('后台处理中')
  done = true
  await act(async () => vi.advanceTimersByTimeAsync(850))
  expect(mount.querySelector('.target-admission-panel')).not.toBeNull()
})

it.each([
  ['analysis', 'uploaded', '解析文档', '取消解析'],
  ['generation', 'targets_ready', '生成 1 条题目与答案', '取消生成'],
  ['quality', 'candidates_ready', '运行 LLM 审核建议', '取消 LLM 审核'],
])('retains a newly submitted %s job when its own initial list arrives late', async (kind, state, start, cancel) => {
  let finish!: (response: Response) => void
  const initial = new Promise<Response>(resolve => { finish = resolve })
  const job = {
    job_id: 'new-job', authoring_dataset_id: 'orders', requested_at: date,
    state: 'queued', phase: 'queued', cancel_requested: false, items: [],
  }
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith(`/${kind}-jobs`)) return init?.method === 'POST' ? Response.json(job) : initial
    if (path.endsWith('/targets')) return Response.json(kind === 'analysis' ? [] : [target])
    if (path.endsWith('/candidates')) return Response.json(kind === 'quality' ? [candidate] : [])
    if (path.endsWith('-jobs')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset({ ...workspace, state })
  await click(start)
  expect(mount.textContent).toContain(cancel)
  await act(async () => finish(Response.json([])))
  expect(mount.textContent).toContain(cancel)
})

it('does not undo a generation retry when a poll from the cancelled attempt returns last', async () => {
  const job = {
    job_id: 'generation-1', authoring_dataset_id: 'orders', requested_at: date, state: 'running',
    provider: 'ollama', cancel_requested: false, items: [{ target_id: target.target_id, state: 'running' }],
  }
  const cancelled = { ...job, state: 'cancelled', items: [{ target_id: target.target_id, state: 'cancelled' }] }
  const retry = { ...job, state: 'queued', items: [{ target_id: target.target_id, state: 'pending' }] }
  let finish!: (response: Response) => void
  const previousPoll = new Promise<Response>(resolve => { finish = resolve })
  let initial = true
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/generation-jobs')) return initial ? Response.json([job]) : previousPoll
    if (path.endsWith('/generation-1/cancel')) return Response.json(cancelled)
    if (path.endsWith('/generation-1/retry')) return Response.json(retry)
    if (path.endsWith('/targets')) return Response.json([target])
    if (path.endsWith('-jobs') || path.endsWith('/candidates')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset({ ...workspace, state: 'targets_ready' })
  initial = false
  await act(async () => vi.advanceTimersByTimeAsync(850))
  await click('取消生成')
  await click('重试失败项')
  expect(mount.textContent).toContain('任务已排队，正在准备生成')
  await act(async () => finish(Response.json([cancelled])))
  expect(mount.textContent).toContain('任务已排队，正在准备生成')
})

it('keeps a cancellation acknowledged while a poll still reports the earlier running state', async () => {
  let finish!: (response: Response) => void
  const previousPoll = new Promise<Response>(resolve => { finish = resolve })
  let reads = 0
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/discovery-jobs')) return ++reads === 1 ? Response.json([active]) : previousPoll
    if (path.endsWith('/discover-orders/cancel')) return Response.json({ ...active, cancel_requested: true })
    if (path.endsWith('-jobs') || path.endsWith('/targets') || path.endsWith('/candidates')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset()
  await click('取消识别')
  const cancel = () => Array.from(mount.querySelectorAll('button')).find(item => item.textContent.trim() === '取消识别')
  expect(cancel()?.disabled).toBe(true)
  await act(async () => finish(Response.json([active])))
  expect(cancel()?.disabled).toBe(true)
})

async function delayDiscoveryResults(whileGenerating = false) {
  let finish!: (response: Response) => void
  const pending = new Promise<Response>(resolve => { finish = resolve })
  let readJobs = 0
  let readTargets = 0
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/orders/discovery-jobs')) {
      if (++readJobs === 1) return Response.json([active])
      if (whileGenerating && readJobs === 2) return Response.json([{ ...active, phase: 'awaiting_model', rule_target_count: 1 }])
      return Response.json([{ ...complete, target_count: whileGenerating ? 2 : 1 }])
    }
    if (path.endsWith('/orders/targets') && ++readTargets > 1) {
      if (readTargets === 2) return pending
      return Response.json(whileGenerating ? [target, { ...target, target_id: 'shipping-address' }] : [target])
    }
    if (path.endsWith('-jobs') || path.endsWith('/targets') || path.endsWith('/candidates')) return Response.json([])
    if (path.endsWith('/authoring/datasets')) return Response.json([workspace])
    if (path.endsWith('/authoring/datasets/orders')) return Response.json(workspace)
    throw new Error('Unexpected request ' + path)
  })
  await openDataset()
  if (!whileGenerating) expect(mount.querySelector('.discovery-job-panel')?.textContent).toContain('已完成')
  expect(mount.querySelector('.target-admission-panel')).toBeNull()
  expect(readTargets).toBe(2)
  return (response = Response.json([target])) => act(async () => finish(response))
}

it('shows discovery targets when the final read finishes after polling has stopped', async () => {
  const finish = await delayDiscoveryResults()
  await finish()
  expect(mount.querySelector('.source-discovery-controls')?.textContent).toContain('共保存 1 个题目目标')
  expect(mount.querySelector('.target-admission-panel')).not.toBeNull()
})

it('discards pending discovery data after switching to a different workspace', async () => {
  const finish = await delayDiscoveryResults()
  await act(async () => mount.querySelector<HTMLButtonElement>('button[aria-label="关闭"]')?.click())
  await openDataset({ ...workspace, authoring_dataset_id: 'returns', source: { ...workspace.source, original_filename: 'returns.docx' } })
  await finish()
  expect(mount.querySelector('[role="dialog"] h2')?.textContent).toBe('returns.docx')
  expect(mount.querySelector('.target-admission-panel')).toBeNull()
  expect(mount.querySelector('.discovery-job-panel')).toBeNull()
})

it('never restores jobs from the replaced document into a newly uploaded workspace', async () => {
  let finish!: (response: Response) => void
  const previousJobs = new Promise<Response>(resolve => { finish = resolve })
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/authoring/datasets') && init?.method === 'POST') return Response.json(replacement)
    if (path.endsWith('/orders/discovery-jobs')) return previousJobs
    if (path.endsWith('-jobs') || path.endsWith('/targets') || path.endsWith('/candidates')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset()
  await replaceDocument()
  await act(async () => finish(Response.json([complete])))
  expect(mount.textContent).toContain('解析文档')
  expect(mount.querySelector('.discovery-job-panel')).toBeNull()
})

it.each([false, true])('applies delayed generation results only to their workspace (replaced=%s)', async replaced => {
  let finish!: (response: Response) => void
  const delayed = new Promise<Response>(resolve => { finish = resolve })
  let done = false
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/authoring/datasets') && init?.method === 'POST') return Response.json(replacement)
    if (path.endsWith('/generation-jobs')) return Response.json([{
      authoring_dataset_id: 'orders', job_id: 'generate', requested_at: date, state: done ? 'completed' : 'running',
      items: [{ target_id: target.target_id, state: done ? 'succeeded' : 'running', candidate_id: done ? candidate.candidate_id : null }],
    }])
    if (path.endsWith('/candidates')) return done ? delayed : Response.json([])
    if (path.endsWith('/targets')) return Response.json([target])
    if (path.endsWith('-jobs')) return Response.json([])
    throw new Error('Unexpected request ' + path)
  })
  await openDataset({ ...workspace, state: 'targets_ready' })
  done = true
  await act(async () => vi.advanceTimersByTimeAsync(850))
  expect(mount.textContent).toContain('所有题目和答案已生成')
  if (replaced) await replaceDocument()
  await act(async () => finish(Response.json([candidate])))
  if (replaced) expect(mount.textContent).not.toContain('运行 LLM 审核建议')
  else expect(mount.textContent).toContain('运行 LLM 审核建议')
})

it('recovers a temporary result failure without restarting discovery or leaving a stale error', async () => {
  const finish = await delayDiscoveryResults()
  await finish(Response.json({ detail: 'Read interrupted' }, { status: 503 }))
  expect(mount.textContent).toContain('Read interrupted')
  await act(async () => vi.advanceTimersByTimeAsync(3000))
  expect(mount.querySelector('.target-admission-panel')).not.toBeNull()
  expect(mount.textContent).not.toContain('Read interrupted')
})

it('keeps final results when an earlier rule snapshot arrives after model completion', async () => {
  const finish = await delayDiscoveryResults(true)
  await act(async () => vi.advanceTimersByTimeAsync(850))
  expect(mount.querySelector('.source-discovery-controls')?.textContent).toContain('共保存 2 个题目目标')
  await finish()
  expect(mount.querySelector('.source-discovery-controls')?.textContent).toContain('共保存 2 个题目目标')
})

it('shows ready rule targets immediately while the optional model is working', async () => {
  const finish = await delayDiscoveryResults(true)
  await finish()
  expect(mount.querySelector('.source-discovery-controls')?.textContent).toContain('共保存 1 个题目目标')
  await act(async () => vi.advanceTimersByTimeAsync(850))
  expect(mount.querySelector('.source-discovery-controls')?.textContent).toContain('共保存 2 个题目目标')
})

it('keeps the pending target request across unrelated catalog renders', async () => {
  const finish = await delayDiscoveryResults()
  await renderDataset({ ...workspace })
  expect(mount.querySelector('.target-admission-panel')).toBeNull()
  await finish()
  expect(mount.querySelector('.target-admission-panel')).not.toBeNull()
})
