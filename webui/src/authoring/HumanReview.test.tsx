// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { localeStorageKey } from '../i18n'
import { LocaleProvider } from '../i18n/LocaleProvider'
import type { AuthoringCandidate, AuthoringDataset, AuthoringTarget } from '../types'
import { ProductDatasetsPage } from './DatasetsPage'
import type { AuthoringJobSnapshots } from './background'
import { requiredQualityDimensions } from './review'

const date = '2026-12-01T00:00:00Z'
const workspace: AuthoringDataset = {
  authoring_dataset_id: 'manual', state: 'candidates_ready', created_at: date, updated_at: date,
  source: { original_filename: 'manual.docx', sha256: '1'.repeat(64), size_bytes: 1 },
  document_id: 'doc', canonical_digest: 'a'.repeat(64), analysis: {}, failure: null,
}
const target: AuthoringTarget = {
  target_id: 'target', capability: 'single_document_retrieval', source_object_ids: ['p1'],
  primary_object_ids: ['p1'], context_object_ids: [], retrieval_route: ['vector'],
  distractor_object_ids: [], confidence: 1, discovery_method: 'rule', flags: [], rationale: '',
  target_revision_digest: 'b'.repeat(64), assessment_result: 'PASS',
  admission_state: 'ADMITTED', generation_eligible: true, admission_assessments: [],
}
const candidate: AuthoringCandidate = {
  candidate_id: 'candidate-a', target_id: 'target', version: 3, state: 'review_required',
  question: '交付地点在哪里？', language: 'zh-CN', source_object_ids: ['p1'], generation_method: 'manual',
  answer_evidence: { answer_kind: 'text', canonical_answer: '杭州', evidence: [{ source_object_id: 'p1' }] },
  gates: [{ gate_id: 'answer_leakage', status: 'PASS', message: 'OK' }],
}
const assessment = {
  quality_schema_version: '1.1', candidate_id: 'candidate-a', candidate_version: 3,
  assessment_id: 'check-3', assessor_identity: 'candidate-quality-policy', stale: false,
  audit_method: 'AUTOMATED_STRUCTURAL', created_at: date, assessment_result: 'REVIEW',
  binding: {
    case_revision_id: 'case-v3', gold_revision_id: 'gold-v3',
    question_revision_digest: 'c'.repeat(64), answer_revision_digest: 'd'.repeat(64),
    gold_semantics_digest: 'e'.repeat(64), target_revision_digest: 'b'.repeat(64),
    canonical_document_digest: 'a'.repeat(64), policy_version: 'authoring-quality-gate/1.1',
    input_digest: 'f'.repeat(64),
  },
  overall_reason: 'semantic quality requires independent human verification',
  findings: requiredQualityDimensions.map(dimension => ({ dimension, reason: 'Verify independently' })),
  alternative_candidates: [{ alternative_id: 'alt-1', canonical_object_id: 'p2', rationale: 'Check scope' }],
}
let mount: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  mount = document.createElement('div')
  root = createRoot(mount)
  localStorage.setItem(localeStorageKey, 'zh-CN')
})

afterEach(async () => {
  await act(async () => root.unmount())
  localStorage.clear()
  vi.unstubAllGlobals()
})

function button(label: string) {
  const item = Array.from(mount.querySelectorAll('button')).find(item => item.textContent.trim() === label)
  if (!item) throw new Error('Missing button ' + label)
  return item
}

async function click(label: string) {
  await act(async () => button(label).click())
}

function field(label: string) {
  const item = Array.from(mount.querySelectorAll('.candidate-review-section label')).find(item => item.querySelector('span')?.textContent === label)
  const control = item?.querySelector<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>('input, textarea, select')
  if (!control) throw new Error('Missing field ' + label)
  return control
}

async function fill(label: string, value: string) {
  await inputValue(field(label), value)
}

async function inputValue(control: HTMLTextAreaElement | HTMLInputElement | HTMLSelectElement, value: string) {
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(control), 'value')?.set
    setter?.call(control, value)
    control.dispatchEvent(new Event(control instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }))
  })
}

async function openReview(load: () => Response | Promise<Response> = () => Response.json([assessment]), action = '载入质量检查') {
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('-jobs')) return Response.json([])
    if (path.endsWith('/targets')) return Response.json([target])
    if (path.endsWith('/candidates')) return Response.json([candidate])
    if (path.endsWith('/candidate-a/quality-assessments') || path.endsWith('/quality-jobs/completed-check/assessments')) return load()
    if (path.endsWith('/candidate-a/quality-assessments/structural')) return load()
    throw new Error('Unexpected request ' + path)
  })
  await renderPage()
  await click('继续编辑')
  await click(action)
}

async function renderPage(authoringJobs: AuthoringJobSnapshots = {}, datasets = [workspace]) {
  await act(async () => {
    root.render(<LocaleProvider><ProductDatasetsPage
      formalDatasets={{ releases: [] }} authoringDatasets={datasets}
      refresh={async () => {}} refreshAuthoring={async () => datasets}
      authoringReconciling={[]} authoringCatalogError="" authoringJobs={authoringJobs}
      observeAuthoringJobs={() => {}} setForegroundAuthoringDataset={() => {}}
    /></LocaleProvider>)
  })
}

async function verifyAll(alternative: 'review' | 'none' = 'review') {
  const items = mount.querySelectorAll<HTMLInputElement>('fieldset input[type="checkbox"]')
  expect(items).toHaveLength(11)
  await act(async () => items.forEach(item => item.click()))
  if (alternative === 'review') {
    await fill('核验结论', 'supporting_only')
    await fill('结论理由', '补充材料未写明地点')
  }
  await fill('本次人工核验说明', '已核对地点及交付条款')
  expect(button('批准答案').disabled).toBe(false)
}

it('clears every decision when the reviewer changes, even if the original reviewer returns', async () => {
  await openReview()
  await verifyAll()
  for (const reviewer of ['second-reviewer', 'local-reviewer']) {
    await fill('审核人', reviewer)
    expect(button('批准答案').disabled).toBe(true)
    expect(mount.querySelectorAll('fieldset input:checked')).toHaveLength(0)
    expect(field('本次人工核验说明').value).toBe('')
    expect(field('核验结论').value).toBe('')
    expect(field('结论理由').value).toBe('')
  }
})

it.each([
  ['问题', '合同约定在哪座城市交付？'],
  ['建议答案', '杭州市'],
  ['原文对象 ID', 'p3'],
])('invalidates verification on the first %s edit and requires a fresh decision after saving', async (label, change) => {
  await openReview(() => Response.json([{ ...assessment, alternative_candidates: [] }]))
  await verifyAll('none')
  await fill(label, change)
  expect(mount.querySelectorAll('fieldset input:checked')).toHaveLength(0)
  expect(mount.textContent).not.toContain('已核对地点及交付条款')
  expect(mount.querySelector('.human-quality-panel button:not(:disabled)')).toBeNull()

  const revised = {
    ...candidate, version: 4, question: label === '问题' ? change : candidate.question,
    answer_evidence: {
      answer_kind: 'text', canonical_answer: label === '建议答案' ? change : '杭州',
      evidence: [{ source_object_id: label === '原文对象 ID' ? change : 'p1' }],
    },
  }
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/candidate-a/review')) return Response.json(revised)
    if (path.endsWith('/candidates')) return Response.json([revised])
    if (path.endsWith('/candidate-a/quality-assessments/structural')) {
      return Response.json({
        ...assessment, candidate_version: 4, assessment_id: 'check-4', alternative_candidates: [],
        binding: { ...assessment.binding, case_revision_id: 'case-v4', gold_revision_id: 'gold-v4', input_digest: '4'.repeat(64) },
      })
    }
    throw new Error('Unexpected request ' + path)
  })
  await click('保存修改')
  await click('重新运行结构检查')
  expect(field(label).value).toBe(change)
  expect(button('批准答案').disabled).toBe(true)
  expect(mount.querySelectorAll('fieldset input:checked')).toHaveLength(0)
  expect(field('本次人工核验说明').value).toBe('')
})

it.each(['载入质量检查', '重新运行结构检查'])('keeps a delayed %s response from a previous reviewer out of the active review', async action => {
  let finish: (response: Response) => void = () => {}
  const delayed = new Promise<Response>(resolve => { finish = resolve })
  const current = { ...assessment, assessor_identity: 'current-check' }
  const load = vi.fn().mockReturnValueOnce(delayed).mockReturnValueOnce(Response.json([current]))
  await openReview(load, action)
  expect(mount.textContent).toContain('正在读取质量评估')
  await fill('审核人', 'second-reviewer')
  await click('载入质量检查')
  await verifyAll()
  const late = { ...assessment, assessor_identity: 'old-check', created_at: '2026-12-02T00:00:00Z' }
  await act(async () => finish(Response.json(action === '载入质量检查' ? [late] : late)))
  expect(mount.textContent).toContain('current-check')
  expect(mount.textContent).not.toContain('old-check')
  expect(button('批准答案').disabled).toBe(false)
})

it.each([
  ['a different candidate', { candidate_id: 'candidate-b' }],
  ['an earlier revision', { candidate_version: 2 }],
  ['an obsolete target', { binding: { ...assessment.binding, target_revision_digest: '0'.repeat(64) } }],
  ['a different document', { binding: { ...assessment.binding, canonical_document_digest: '0'.repeat(64) } }],
  ['missing Gold evidence', { binding: { ...assessment.binding, gold_semantics_digest: '' } }],
  ['a missing binding', { binding: undefined }],
  ['an unverified freshness flag', { stale: undefined }],
  ['a prior human decision', { audit_method: 'HUMAN_VERIFIED', assessor_identity: 'another-reviewer' }],
])('offers a new local check instead of a checklist for %s', async (_reason, invalid) => {
  await openReview(() => Response.json([{ ...assessment, ...invalid }]))
  expect(mount.querySelector('.quality-checklist')).toBeNull()
  expect(button('重新运行结构检查').disabled).toBe(false)
  expect(mount.textContent).not.toContain('another-reviewer')
})

it('explains a self-approval refusal and sends only the next reviewer’s fresh decision', async () => {
  await openReview()
  await verifyAll()
  const submissions: unknown[] = []
  const approved = { ...candidate, state: 'approved' }
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/candidate-a/review')) {
      submissions.push(JSON.parse(String(init?.body)))
      if (submissions.length === 1) return Response.json({ detail: 'author cannot approve their own Case or Gold' }, { status: 400 })
      return Response.json(approved)
    }
    if (path.endsWith('/candidates')) return Response.json([approved])
    if (path.endsWith('/publication-plan')) return Response.json({
      selection_digest: '4'.repeat(64), eligible_case_ids: ['case-a'], members: [{
        case_id: 'case-a', candidate_id: 'candidate-a', target_id: 'target', question: candidate.question,
        eligible: true, reason: null, successor_target_id: null, replacement_case_ids: [],
      }],
    })
    throw new Error('Unexpected request ' + path)
  })
  await click('批准答案')
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('另一位审核人')
  await fill('审核人', 'independent')
  expect(mount.querySelector('[role="alert"]')).toBeNull()
  expect(button('批准答案').disabled).toBe(true)
  await verifyAll()
  await fill('本次人工核验说明', '独立比对交付条款')
  await fill('结论理由', '说明中没有城市')
  await click('批准答案')
  expect(submissions).toMatchObject([
    { reviewer: 'local-reviewer', decision: 'accept', expected_candidate_version: 3 },
    {
      reviewer: 'independent', decision: 'accept', expected_candidate_version: 3,
      quality_decision: {
        overall_reason: '独立比对交付条款',
        alternative_reviews: [{ alternative_id: 'alt-1', reason: '说明中没有城市', decision: 'supporting_only' }],
      },
    },
  ])
  expect(mount.textContent).toContain('候选题已审核通过')
  expect(mount.querySelector('.publication-panel')?.textContent).toContain('交付地点在哪里？')
})

it('preserves an in-progress verification when returning from the source in the same revision', async () => {
  await openReview()
  await verifyAll()
  vi.stubGlobal('fetch', async () => Response.json({
    document_id: 'doc', filename: 'manual.docx',
    blocks: [{ block_id: 'p1', object_ids: ['p1'], kind: 'paragraph', text: '货物交付地点为杭州。', cells: [] }],
  }))
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => callback(0))
  const preview = mount.querySelector<HTMLButtonElement>('.alternative-review button')
  if (!preview) throw new Error('Missing evidence preview')
  await act(async () => preview.click())
  expect(mount.textContent).toContain('货物交付地点为杭州')
  await click('返回题目')
  expect(field('本次人工核验说明').value).toBe('已核对地点及交付条款')
  expect(button('批准答案').disabled).toBe(false)
  const confirm = vi.fn(() => false)
  vi.stubGlobal('confirm', confirm)
  await act(async () => mount.querySelector<HTMLButtonElement>('button[aria-label="关闭"]')?.click())
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining('未保存'))
  expect(mount.querySelector('[role="dialog"]')).not.toBeNull()
})

it('never attributes a delayed self-approval refusal to a new reviewer', async () => {
  await openReview()
  await verifyAll()
  let finish: (response: Response) => void = () => {}
  const pending = new Promise<Response>(resolve => { finish = resolve })
  vi.stubGlobal('fetch', () => pending)
  await click('批准答案')
  await fill('审核人', 'independent')
  await act(async () => finish(Response.json({ detail: 'author cannot approve their own Case or Gold' }, { status: 400 })))
  expect(mount.querySelector('[role="alert"]')).toBeNull()
  expect(button('批准答案').disabled).toBe(true)
  await verifyAll()
})

it('reloads a concurrently changed question after a conflict and discards the rejected decision', async () => {
  await openReview()
  await verifyAll()
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/candidate-a/review')) {
      return Response.json({ detail: 'candidate version changed' }, { status: 409 })
    }
    if (path.endsWith('/candidates')) return Response.json([{ ...candidate, version: 4, question: '实际交货城市是哪里？' }])
    throw new Error('Unexpected request ' + path)
  })
  await click('批准答案')
  expect(field('问题').value).toBe('实际交货城市是哪里？')
  expect(mount.querySelectorAll('fieldset input:checked')).toHaveLength(0)
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('重新核验')
  expect(button('载入质量检查').disabled).toBe(false)
})

function completedQualityJob(assessmentId: string) {
  const item = {
    candidate_id: 'candidate-a', assessment_id: assessmentId, state: 'succeeded' as const, attempts: 1,
    error_code: null, error_detail: null, started_at: date, completed_at: date,
  }
  return {
    authoring_dataset_id: 'manual', job_id: 'completed-check', state: 'completed' as const,
    provider: 'ollama', seed: 0, remote_consent: false, cancel_requested: false,
    requested_at: date, started_at: date, completed_at: date, items: [item],
  }
}

it('requires fresh confirmation when a completed quality job brings a new binding for the same candidate version', async () => {
  const updated = {
    ...assessment, assessment_id: 'check-4', assessor_identity: 'new-assessor',
    binding: { ...assessment.binding, gold_revision_id: 'gold-v4', input_digest: '4'.repeat(64) },
  }
  const load = vi.fn().mockReturnValueOnce(Response.json([assessment])).mockReturnValueOnce(Response.json([updated]))
  await openReview(load)
  await verifyAll()
  await renderPage({ manual: { quality: completedQualityJob(updated.assessment_id) } })
  expect(mount.querySelector('.quality-technical-details')?.textContent).toContain('new-assessor')
  expect(button('批准答案').disabled).toBe(true)
  expect(field('核验结论').value).toBe('')
  expect(field('本次人工核验说明').value).toBe('')
  expect(mount.querySelectorAll('fieldset input:checked')).toHaveLength(0)
})

it('isolates workspaces with identical candidate identifiers even when an old check finishes last', async () => {
  let finish: (response: Response) => void = () => {}
  const pending = new Promise<Response>(resolve => { finish = resolve })
  const second = { ...workspace, authoring_dataset_id: 'second', source: { ...workspace.source, original_filename: 'second.docx' } }
  const load = vi.fn().mockReturnValueOnce(pending).mockReturnValueOnce(Response.json([{ ...assessment, assessor_identity: 'second-check' }]))
  await openReview(load)
  await act(async () => mount.querySelector<HTMLButtonElement>('button[aria-label="关闭"]')?.click())
  await renderPage({}, [second])
  await click('继续编辑')
  await click('载入质量检查')
  await verifyAll()
  await act(async () => finish(Response.json([{ ...assessment, assessor_identity: 'first-check' }])))
  expect(mount.querySelector('[role="dialog"] h2')?.textContent).toBe('second.docx')
  expect(mount.querySelector('.quality-technical-details')?.textContent).toContain('second-check')
  expect(button('批准答案').disabled).toBe(false)
})

it('shows a late assessment after the last quality poll without a manual reload', async () => {
  vi.useFakeTimers()
  try {
    let finish!: (response: Response) => void
    const pending = new Promise<Response>(resolve => { finish = resolve })
    let reads = 0
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      const path = new URL(String(input)).pathname
      if (path.endsWith('/quality-jobs')) {
        const done = ++reads > 1
        return Response.json([{
          authoring_dataset_id: 'manual', job_id: 'check-candidates', state: done ? 'completed' : 'running',
          provider: 'ollama', seed: 0, remote_consent: false, cancel_requested: false,
          requested_at: date, started_at: date, completed_at: done ? date : null,
          items: [{
            candidate_id: 'candidate-a', assessment_id: done ? 'check-3' : null, state: done ? 'succeeded' : 'running',
            attempts: 1, error_code: null, error_detail: null, started_at: date, completed_at: done ? date : null,
          }],
        }])
      }
      if (path.endsWith('/quality-jobs/check-candidates/assessments')) return pending
      if (path.endsWith('-jobs')) return Response.json([])
      if (path.endsWith('/targets')) return Response.json([target])
      if (path.endsWith('/candidates')) return Response.json([candidate])
      throw new Error('Unexpected request ' + path)
    })
    await renderPage()
    await click('继续编辑')
    expect(mount.querySelector('.quality-job-panel')?.textContent).toContain('已处理 0 / 1')
    await act(async () => vi.advanceTimersByTimeAsync(1000))
    expect(mount.querySelector('.quality-job-panel')?.textContent).toContain('已处理 1 / 1')
    expect(mount.querySelector('.quality-technical-details')).toBeNull()
    await act(async () => vi.advanceTimersByTimeAsync(3000))
    await act(async () => finish(Response.json([assessment])))
    expect(reads).toBe(2)
    expect(mount.querySelector('.quality-technical-details')?.textContent).toContain('candidate-quality-policy')
    await verifyAll()
  } finally {
    vi.useRealTimers()
  }
})


it('records the selected identity on both manual proposals and independent answer updates', async () => {
  const writes: unknown[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (init?.method === 'POST') {
      writes.push(JSON.parse(String(init.body)))
      return Response.json({ ...candidate, candidate_id: path.includes('/candidate-a/') ? 'candidate-a' : 'new' })
    }
    if (path.endsWith('-jobs')) return Response.json([])
    if (path.endsWith('/targets')) return Response.json([target])
    if (path.endsWith('/candidates')) return Response.json([{ ...candidate, answer_evidence: null, state: 'draft' }])
    throw new Error('Unexpected request ' + path)
  })
  await renderPage()
  await click('继续编辑')
  await fill('审核人', '  person-a  ')
  const form = mount.querySelector('.manual-question-form')!
  await act(async () => form.closest('details')!.querySelector('summary')!.click())
  const [question, answer] = form.querySelectorAll('textarea')
  await inputValue(question, '交付日期是什么时候？')
  await inputValue(answer, '星期三')
  await click('加入审核队列')
  expect(writes).toEqual([
    expect.objectContaining({ editor: 'person-a', question: '交付日期是什么时候？' }),
    expect.objectContaining({ editor: 'person-a', resolution: expect.objectContaining({ canonical_answer: '星期三' }) }),
  ])
  await fill('审核人', '')
  await inputValue(mount.querySelector<HTMLTextAreaElement>('[placeholder="根据已冻结原文独立填写答案"]')!, '杭州')
  expect(button('保存答案').disabled).toBe(true)
  await fill('审核人', 'person-b')
  await click('保存答案')
  expect(writes[2]).toEqual(expect.objectContaining({ editor: 'person-b', expected_candidate_version: 3 }))
})

it('keeps the created question and unsaved answer when a two-step manual submission fails', async () => {
  const endpoints: string[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('-jobs')) return Response.json([])
    if (path.endsWith('/targets')) return Response.json([target])
    if (init?.method !== 'POST') return Response.json([])
    endpoints.push(path.split('/').pop()!)
    if (path.endsWith('/candidates')) return Response.json({ ...candidate, state: 'draft', answer_evidence: null })
    if (endpoints.length === 2) return Response.json({ detail: 'Save interrupted' }, { status: 503 })
    return Response.json(candidate)
  })
  await renderPage()
  await click('继续编辑')
  const [question, answer] = mount.querySelectorAll<HTMLTextAreaElement>('.manual-question-form textarea')
  await inputValue(question, candidate.question)
  await inputValue(answer, '杭州')
  await click('加入审核队列')
  expect(question.value).toBe('')
  expect(mount.querySelector<HTMLTextAreaElement>('[placeholder="根据已冻结原文独立填写答案"]')?.value).toBe('杭州')
  await click('保存答案')
  expect(endpoints).toEqual(['candidates', 'resolve', 'resolve'])
})

it('loads exact results once per terminal quality job and leaves stale candidates unverified', async () => {
  const ids = ['candidate-a', 'candidate-b']
  const reads: string[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/quality-jobs')) return Response.json([{
      authoring_dataset_id: 'manual', job_id: 'batch', state: 'completed',
      requested_at: date, started_at: date, completed_at: date,
      items: ids.map((candidate_id, i) => ({ candidate_id, assessment_id: 'receipt-' + i, state: 'succeeded' })),
    }])
    if (path.endsWith('-jobs')) return Response.json([])
    if (path.endsWith('/targets')) return Response.json([target])
    if (path.endsWith('/candidates')) return Response.json(ids.map(candidate_id => ({ ...candidate, candidate_id })))
    reads.push(path)
    return Response.json(ids.map((candidate_id, i) => ({
      ...assessment, candidate_id, assessment_id: 'receipt-' + i, assessor_identity: 'assessor-' + i, stale: i === 1,
    })))
  })
  await renderPage()
  await click('继续编辑')
  expect(reads).toHaveLength(1)
  expect(reads[0]).toMatch(/\/manual\/quality-jobs\/batch\/assessments$/)
  expect(mount.textContent).toContain('assessor-0')
  expect(mount.textContent).not.toContain('assessor-1')
})

it('restores manual loading when a cancelled batch supersedes a pending receipt', async () => {
  let finish!: (response: Response) => void
  const pending = new Promise<Response>(resolve => { finish = resolve })
  const manual = { ...assessment, assessor_identity: 'manual-reload' }
  const load = vi.fn().mockReturnValueOnce(Response.json([]))
    .mockReturnValueOnce(pending).mockReturnValueOnce(Response.json([manual]))
  await openReview(load)
  const job = completedQualityJob(assessment.assessment_id)
  await renderPage({ manual: { quality: job } })
  expect(mount.textContent).toContain('正在读取质量评估')
  await renderPage({ manual: { quality: {
    ...job, job_id: 'new-batch', state: 'cancelled', cancel_requested: true,
    requested_at: '2026-12-02T00:00:00Z', items: [{ ...job.items[0], state: 'cancelled', assessment_id: null }],
  } } })
  expect(mount.textContent).not.toContain('正在读取质量评估')
  await click('载入质量检查')
  await verifyAll()
  await act(async () => finish(Response.json([assessment])))
  expect(mount.querySelector('.quality-technical-details')?.textContent).toContain('manual-reload')
  expect(button('批准答案').disabled).toBe(false)
})
