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
  const resume = Array.from(mount.querySelectorAll('button')).find(item => item.textContent.trim() === '继续编辑')
  if (!resume) throw new Error('Missing resume button')
  await act(async () => resume.click())
}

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
