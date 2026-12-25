// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { localeStorageKey } from '../i18n'
import { LocaleProvider } from '../i18n/LocaleProvider'
import type { AuthoringDataset, PublicationMember, PublicationPlan } from '../types'
import { ProductDatasetsPage } from './DatasetsPage'

const date = '2026-12-12T00:00:00Z'
const workspace: AuthoringDataset = {
  authoring_dataset_id: 'paper', state: 'approved', created_at: date, updated_at: date,
  source: { original_filename: 'paper.docx', sha256: '2'.repeat(64), size_bytes: 1 },
  document_id: 'doc', canonical_digest: '1'.repeat(64), analysis: {}, failure: null,
}
const current: PublicationMember = {
  case_id: 'case-current', candidate_id: 'candidate-current', target_id: 't2',
  question: '实际交付城市是哪里？', eligible: true, reason: null,
  successor_target_id: null, replacement_case_ids: [],
}
const plan: PublicationPlan = {
  selection_digest: 'a'.repeat(64), eligible_case_ids: ['case-current'], members: [current],
}
const obsolete: PublicationMember = {
  case_id: 'case-old', candidate_id: 'candidate-old', target_id: 't1', question: '原定交付城市是哪里？',
  eligible: false, reason: 'superseded', successor_target_id: 't2', replacement_case_ids: ['case-current'],
}
const revised: PublicationPlan = { ...plan, members: [obsolete, current] }
const published = {
  dataset_id: 'paper', release_id: 'paper-v1', name: 'paper', version: '1.0.0',
  case_count: 1, gold_count: 1, case_ids: ['case-current'],
}

const target = {
  target_id: 't2', capability: 'single_document_retrieval', source_object_ids: ['p1'],
  primary_object_ids: ['p1'], context_object_ids: [], retrieval_route: ['vector'],
  distractor_object_ids: [], confidence: 1, discovery_method: 'rule', flags: [], rationale: '',
  target_revision_digest: 'b'.repeat(64), assessment_result: 'PASS',
  admission_state: 'ADMITTED', generation_eligible: true, admission_assessments: [],
}

let mount: HTMLDivElement
let root: Root

beforeEach(({ task }) => {
  // Each test opens an independent workspace even when the page has a warm catalog cache.
  workspace.authoring_dataset_id = `paper-${task.id}`
  published.dataset_id = workspace.authoring_dataset_id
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
  const found = Array.from(mount.querySelectorAll('button')).find(button => button.textContent.trim() === label)
  if (!found) throw new Error('Missing button ' + label)
  return found
}

async function click(label: string) {
  await act(async () => button(label).click())
}

function choice(label: string) {
  const row = Array.from(mount.querySelectorAll('.publication-panel label')).find(item => item.textContent.includes(label))
  const input = row?.querySelector<HTMLInputElement>('input[type="checkbox"]')
  if (!input) throw new Error('Missing publication choice ' + label)
  return input
}

async function openPublication({
  read = () => Response.json(plan),
  publish = () => Response.json(published, { status: 201 }),
}: {
  read?: (id: string) => Response | Promise<Response>
  publish?: () => Response | Promise<Response>
} = {}) {
  const submissions: unknown[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('-jobs')) return Response.json([])
    if (path.endsWith('/targets')) return Response.json([target])
    if (path.endsWith('/targets/t2/revisions') && init?.method === 'POST') return Response.json({
      superseded: { ...target, superseded_by_target_id: 't3', generation_eligible: false },
      successor: { ...target, target_id: 't3', parent_target_id: 't2', admission_state: 'PENDING', generation_eligible: false },
    })
    if (path.endsWith('/candidates')) return Response.json([{
      candidate_id: 'candidate-current', target_id: 't2', question: '已批准的候选题',
      state: 'approved', gates: [], version: 1, answer_evidence: { answer_kind: 'text', canonical_answer: '杭州' },
    }])
    const base = '/api/v1/authoring/datasets/'
    if ((init?.method ?? 'GET') === 'GET') {
      for (const id of [workspace.authoring_dataset_id, 'other']) {
        if (path === `${base}${id}/publication-plan`) return read(id)
      }
    }
    if (path === `${base}${workspace.authoring_dataset_id}/formal-releases` && init?.method === 'POST') {
      submissions.push(JSON.parse(String(init.body)))
      return publish()
    }
    throw new Error('Unexpected request ' + path)
  })
  await openWorkspace(workspace)
  return submissions
}

async function openWorkspace(dataset: AuthoringDataset) {
  await act(async () => {
    root.render(<LocaleProvider><ProductDatasetsPage
      formalDatasets={{ releases: [] }} authoringDatasets={[dataset]}
      refresh={async () => {}} refreshAuthoring={async () => [dataset]}
      authoringReconciling={[]} authoringCatalogError="" authoringJobs={{}}
      observeAuthoringJobs={() => {}} setForegroundAuthoringDataset={() => {}}
    /></LocaleProvider>)
  })
  await click('继续编辑')
}

it('shows the approved publication plan and freezes the displayed selection with its digest', async () => {
  const submissions = await openPublication()
  expect(choice('实际交付城市是哪里？').checked).toBe(true)
  await click('确认并发布')
  expect(submissions).toEqual([{
    actor: 'local-release-manager', display_name: 'paper', release_version: '1.0.0',
    case_ids: ['case-current'], selection_digest: 'a'.repeat(64),
  }])
  expect(mount.querySelector('[role="dialog"]')).toBeNull()
  expect(mount.textContent).toContain('正式数据集已发布')
  expect(mount.textContent).toContain('已核对 1 题')
})

it('shows every successor and requires explicit replacement again after changing the selection', async () => {
  const second = { ...current, case_id: 'case-other', candidate_id: 'candidate-other', question: '实际交付地址是什么？' }
  const read = () => Response.json({
    selection_digest: 'c'.repeat(64), eligible_case_ids: ['case-other', 'case-current'],
    members: [{ ...obsolete, replacement_case_ids: ['case-current', 'case-other'] }, current, second],
  })
  const submissions = await openPublication({ read })
  expect(choice('原定交付城市是哪里？').disabled).toBe(true)
  expect(choice('原定交付城市是哪里？').checked).toBe(false)
  const history = choice('原定交付城市是哪里？').closest('article')
  expect(history?.textContent).toContain('目标已被修订')
  expect(history?.textContent).toContain('后继目标 t2')
  expect(history?.textContent).toContain('实际交付城市是哪里？')
  expect(history?.textContent).toContain('实际交付地址是什么？')
  await click('确认并发布')
  expect(submissions).toEqual([])
  await act(async () => choice('确认改用已选后继题').click())
  expect(button('确认并发布').disabled).toBe(false)
  await act(async () => choice('实际交付地址是什么？').click())
  expect(choice('确认改用已选后继题').checked).toBe(false)
  expect(button('确认并发布').disabled).toBe(true)
  await act(async () => choice('确认改用已选后继题').click())
  await click('确认并发布')
  expect(submissions).toMatchObject([{ case_ids: ['case-current'], selection_digest: 'c'.repeat(64) }])
})

it.each([
  ['superseded', '后继目标尚无获批题目'],
  ['not_admitted', '目标未获准入'],
  ['missing_target', '找不到制题目标'],
])('explains %s when there is no replacement and requires explicit exclusion', async (reason, explanation) => {
  const removed = { ...obsolete, reason, successor_target_id: reason === 'superseded' ? 't3' : null, replacement_case_ids: [] }
  const read = () => Response.json({ ...plan, members: [removed, current] })
  const submissions = await openPublication({ read })
  expect(mount.querySelector('.publication-panel')?.textContent).toContain(explanation)
  expect(button('确认并发布').disabled).toBe(true)
  await act(async () => choice('确认排除此题').click())
  await click('确认并发布')
  expect(submissions).toMatchObject([{ case_ids: ['case-current'] }])
})

it('does not allow an empty release when only superseded questions remain', async () => {
  const read = () => Response.json({ ...plan, eligible_case_ids: [], members: [{ ...obsolete, replacement_case_ids: [] }] })
  const submissions = await openPublication({ read })
  expect(choice('原定交付城市是哪里？').disabled).toBe(true)
  expect(mount.querySelector('.publication-panel')?.textContent).toContain('没有可发布的题目')
  expect(button('确认并发布').disabled).toBe(true)
  await click('确认并发布')
  expect(submissions).toEqual([])
})

it('blocks a stale plan after a conflict and requires a new confirmation before retrying', async () => {
  const read = vi.fn()
    .mockReturnValueOnce(Response.json(revised))
    .mockReturnValueOnce(Response.json({ ...revised, selection_digest: 'b'.repeat(64) }))
  const publish = vi.fn()
    .mockReturnValueOnce(Response.json({ detail: 'Case case-old cannot be published (superseded)' }, { status: 409 }))
    .mockReturnValueOnce(Response.json(published, { status: 201 }))
  const submissions = await openPublication({ read, publish })
  await act(async () => choice('确认改用已选后继题').click())
  await click('确认并发布')
  expect(button('确认并发布').disabled).toBe(true)
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('刷新发布清单')
  await click('确认并发布')
  expect(submissions).toHaveLength(1)
  await click('刷新发布清单')
  expect(choice('确认改用已选后继题').checked).toBe(false)
  expect(button('确认并发布').disabled).toBe(true)
  await act(async () => choice('确认改用已选后继题').click())
  await click('确认并发布')
  expect(submissions).toMatchObject([
    { selection_digest: 'a'.repeat(64), case_ids: ['case-current'] },
    { selection_digest: 'b'.repeat(64), case_ids: ['case-current'] },
  ])
})

it.each([
  ['an obsolete selection', { eligible_case_ids: ['case-current', 'case-old'] }],
  ['an unapproved selection', { eligible_case_ids: ['case-current', 'case-unknown'] }],
  ['a missing eligible member', { eligible_case_ids: [] }],
  ['duplicate members', { members: [current, current] }],
  ['an unknown successor', { members: [current, { ...obsolete, replacement_case_ids: ['case-unknown'] }] }],
  ['a replacement with no successor target', { members: [current, { ...obsolete, successor_target_id: null }] }],
  ['duplicate replacement cases', { members: [current, { ...obsolete, replacement_case_ids: ['case-current', 'case-current'] }] }],
  ['a missing digest', { selection_digest: undefined }],
])('refuses a plan with %s instead of silently changing the selection', async (_reason, invalid) => {
  const submissions = await openPublication({ read: () => Response.json({ ...revised, ...invalid }) })
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('发布清单不完整或有冲突')
  expect(button('确认并发布').disabled).toBe(true)
  await click('确认并发布')
  expect(submissions).toEqual([])
})

it.each([
  ['different members', { case_ids: ['case-old'] }],
  ['an incomplete receipt', { case_ids: undefined }],
  ['a different workspace', { dataset_id: 'another' }],
  ['a different version', { version: '2.0.0' }],
  ['an inconsistent count', { case_count: 2 }],
  ['missing approved answers', { gold_count: 0 }],
])('keeps the workspace open and avoids announcing success for %s', async (_reason, invalid) => {
  const submissions = await openPublication({ publish: () => Response.json({ ...published, ...invalid }, { status: 201 }) })
  await click('确认并发布')
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('发布结果与确认清单不一致')
  expect(mount.textContent).not.toContain('正式数据集已发布')
  expect(button('确认并发布').disabled).toBe(true)
  await click('确认并发布')
  expect(submissions).toHaveLength(1)
})

it('never lets a delayed publication response close a different workspace', async () => {
  let finish: (response: Response) => void = () => {}
  const pending = new Promise<Response>(resolve => { finish = resolve })
  const submissions = await openPublication({ publish: () => pending })
  await click('确认并发布')
  expect(button('确认并发布').disabled).toBe(true)
  await act(async () => mount.querySelector<HTMLButtonElement>('button[aria-label="关闭"]')?.click())
  await openWorkspace({ ...workspace, authoring_dataset_id: 'other', source: { ...workspace.source, original_filename: 'other.docx' } })
  await act(async () => finish(Response.json(published, { status: 201 })))
  expect(mount.querySelector('[role="dialog"] h2')?.textContent).toBe('other.docx')
  expect(mount.textContent).not.toContain('正式数据集已发布')
  expect(submissions).toHaveLength(1)
})

it('replaces an already confirmed plan immediately when the operator corrects a target', async () => {
  const expired = { ...current, eligible: false, reason: 'superseded', successor_target_id: 't3' }
  const read = vi.fn()
    .mockReturnValueOnce(Response.json(revised))
    .mockReturnValueOnce(Response.json({ selection_digest: '3'.repeat(64), members: [expired], eligible_case_ids: [] }))
  const submissions = await openPublication({ read })
  await act(async () => choice('确认改用已选后继题').click())
  expect(button('确认并发布').disabled).toBe(false)
  const reason = Array.from(mount.querySelectorAll('label')).find(label => label.textContent.includes('创建新修订的原因'))?.querySelector('textarea')
  if (!reason) throw new Error('Missing target correction field')
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set?.call(reason, '修订交付条款')
    reason.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await click('创建纠错修订')
  expect(button('确认并发布').disabled).toBe(true)
  expect(choice('实际交付城市是哪里？').disabled).toBe(true)
  expect(mount.querySelector('.publication-panel')?.textContent).toContain('后继目标 t3')
  expect(submissions).toEqual([])
})

it('ignores late plans and confirmation from before a refresh', async () => {
  let finish: (response: Response) => void = () => {}
  const pending = new Promise<Response>(resolve => { finish = resolve })
  const read = vi.fn()
    .mockReturnValueOnce(Response.json(revised))
    .mockReturnValueOnce(pending)
    .mockReturnValueOnce(Response.json({ ...revised, selection_digest: 'd'.repeat(64) }))
  const submissions = await openPublication({ read })
  await act(async () => choice('确认改用已选后继题').click())
  await click('刷新发布清单')
  expect(button('确认并发布').disabled).toBe(true)
  await click('刷新发布清单')
  expect(choice('确认改用已选后继题').checked).toBe(false)
  await act(async () => choice('确认改用已选后继题').click())
  await act(async () => finish(Response.json(plan)))
  await click('确认并发布')
  expect(submissions).toMatchObject([{ selection_digest: 'd'.repeat(64), case_ids: ['case-current'] }])
})

it('requires a nonempty subset and locks the release metadata while publishing', async () => {
  let finish: (response: Response) => void = () => {}
  const pending = new Promise<Response>(resolve => { finish = resolve })
  const submissions = await openPublication({ publish: () => pending })
  await act(async () => choice('实际交付城市是哪里？').click())
  expect(button('确认并发布').disabled).toBe(true)
  await act(async () => choice('实际交付城市是哪里？').click())
  await click('确认并发布')
  expect(mount.querySelectorAll('.publication-controls input:disabled')).toHaveLength(2)
  expect(choice('实际交付城市是哪里？').disabled).toBe(true)
  await click('确认并发布')
  await act(async () => finish(Response.json(published, { status: 201 })))
  expect(submissions).toHaveLength(1)
})

it('can exclude an unselected replacement while publishing other eligible questions in canonical order', async () => {
  const extra = { ...current, replacement_case_ids: [], target_id: 'unrelated' }
  const read = () => Response.json({
    ...revised, eligible_case_ids: ['case-last', 'case-current', 'case-first'],
    members: [...revised.members,
      { ...extra, question: '交付截止日是哪天？', case_id: 'case-last', candidate_id: 'last' },
      { ...extra, question: '谁负责验收？', case_id: 'case-first', candidate_id: 'first' },
    ],
  })
  const publish = () => Response.json({ ...published, case_count: 2, gold_count: 2, case_ids: ['case-first', 'case-last'] })
  const submissions = await openPublication({ read, publish })
  await act(async () => choice('实际交付城市是哪里？').click())
  expect(choice('确认排除此题').checked).toBe(false)
  await act(async () => choice('确认排除此题').click())
  await click('确认并发布')
  expect(submissions).toMatchObject([{ case_ids: ['case-first', 'case-last'] }])
  expect(mount.textContent).toContain('已核对 2 题')
})
