// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { localeStorageKey } from '../i18n'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { NewEvaluationPage } from './ProductPages'

const release = {
  release_id: 'release-a', dataset_id: 'dataset-a', name: 'Dataset A', version: '1.0.0',
  release_digest: 'sha256:release', parent_release_id: null, case_count: 8, gold_count: 8,
  canonical_digest: 'sha256:canonical', validation_report_digest: 'sha256:validation',
  runnable: true, runtime_reason: null,
}
const system = {
  system_id: 'worker', profile_id: 'worker', profile_version: '1.0.0',
  display_name: 'Synthetic Worker', profile_available: true, readiness_current: true,
}
const profile = { ...system, query_modes: [], model_binding: 'worker_managed' }
const draft = {
  mode: 'basic', dataset_release_id: release.release_id, system_id: system.system_id,
  profile_id: system.profile_id, profile_version: system.profile_version, display_name: 'Trial',
  case_ids: null, adapter_overrides: {}, query_overrides: {}, metric_overrides: {}, seed: 0, repetitions: 1,
  created_at: '2026-11-24T00:00:00Z', updated_at: '2026-11-24T00:00:00Z', runtime_model_selection: null,
  draft_id: 'draft-a', draft_digest: 'sha256:' + 'a'.repeat(64), finalized: false,
}
const preview = {
  draft_digest: draft.draft_digest, preview_digest: 'sha256:' + 'b'.repeat(64),
  experiment: { experiment_id: 'exp-a', seed: 0, repetitions: 1, case_ids: ['q-1'], adapter_config: {} },
  remote_confirmation_required: true, finalized: false, queue_requested: null, job: null,
}
const job = { job_id: 'job-a', status: 'queued', experiment: preview.experiment }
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
  const found = Array.from(mount.querySelectorAll('button')).find(item => item.textContent.trim() === label)
  if (!found) throw new Error('Missing button ' + label)
  return found
}

async function click(label: string) {
  await act(async () => button(label).click())
}

async function renderDraft({
  systems = [system],
  save = () => Response.json(saved),
  copiedPreview,
  saved = draft, snapshot = preview, finalize = () => Response.json({ replayed: false, job, experiment: snapshot.experiment }),
}: {
  saved?: object
  systems?: (typeof system)[]
  save?: () => Response
  copiedPreview?: typeof preview
  snapshot?: Omit<typeof preview, 'job' | 'queue_requested'> & { job: typeof job | null; queue_requested: boolean | null }
  finalize?: () => Response
} = {}) {
  const onQueued = vi.fn()
  const submissions: unknown[] = []
  const saves: unknown[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname
    if (path === '/api/v1/product/profiles') return Response.json([profile])
    if (path === '/api/v1/product/systems') return Response.json(systems)
    if (path === '/api/v1/product/evaluation-drafts') {
      if (init?.method !== 'POST') return Response.json([saved])
      saves.push(JSON.parse(String(init.body)))
      return save()
    }
    if (path === '/api/v1/product/evaluation-drafts/draft-a/preview') return Response.json(snapshot)
    if (path === '/api/v1/product/evaluation-drafts/draft-b/preview' && copiedPreview) return Response.json(copiedPreview)
    if (path === '/api/v1/product/evaluation-drafts/' + (copiedPreview ? 'draft-b' : 'draft-a') + '/finalize') {
      submissions.push(JSON.parse(String(init?.body)))
      return finalize()
    }
    throw new Error('Unexpected request ' + path)
  })
  await act(async () => {
    root.render(<LocaleProvider><NewEvaluationPage formalDatasets={{ releases: [release] }} jobs={[]} onJobObserved={vi.fn()} onQueued={onQueued} /></LocaleProvider>)
  })
  return { onQueued, submissions, saves }
}

it('names the remote service in the preview and binds consent to exactly that preview', async () => {
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
  vi.stubGlobal('confirm', confirm)
  const service = 'https://remote.invalid'
  const { onQueued, submissions } = await renderDraft({
    snapshot: { ...preview, experiment: { ...preview.experiment, adapter_config: { service_url: service } } },
  })
  await click('检查配置')
  await click('确认并运行')
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining('远程'))
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining(service))
  expect(submissions).toEqual([])
  await click('确认并运行')
  expect(submissions).toEqual([{ queue: true, preview_digest: preview.preview_digest, confirm_remote: true }])
  expect(onQueued).toHaveBeenCalledWith(job)
})

it('never offers a different revision that replaced this draft before preview completed', async () => {
  const { submissions } = await renderDraft({
    snapshot: { ...preview, draft_digest: 'sha256:' + 'c'.repeat(64) },
  })
  await click('检查配置')
  expect(button('确认并运行').disabled).toBe(true)
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('重新检查')
  expect(mount.textContent).not.toContain('exp-a')
  expect(submissions).toEqual([])
})

it('requires a new review after a conflicting submission and never reuses a remote confirmation', async () => {
  const confirm = vi.fn().mockReturnValueOnce(true).mockReturnValueOnce(false)
  vi.stubGlobal('confirm', confirm)
  const { onQueued, submissions } = await renderDraft({
    finalize: () => Response.json({ detail: 'evaluation inputs changed' }, { status: 409 }),
  })
  await click('检查配置')
  await click('确认并运行')
  expect(button('确认并运行').disabled).toBe(true)
  expect(mount.querySelector('[role="alert"]')?.textContent).toContain('重新检查')
  await click('检查配置')
  await click('确认并运行')
  expect(confirm).toHaveBeenCalledTimes(2)
  expect(submissions).toHaveLength(1)
  expect(onQueued).not.toHaveBeenCalled()
})

it('previews a custom case and metric selection without rewriting it or showing default values', async () => {
  const settings = { seed: 7, repetitions: 2, case_ids: ['q-7'] }
  const saved = { ...draft, ...settings, metric_overrides: { retrieval_ks: [2, 6] } }
  const snapshot = {
    ...preview, remote_confirmation_required: false,
    experiment: { ...preview.experiment, ...settings, metric_config: saved.metric_overrides },
  }
  const { saves, submissions } = await renderDraft({ saved, snapshot })
  await click('检查配置')
  expect(saves).toEqual([])
  expect(mount.textContent).toContain('只读')
  expect(mount.textContent).toContain('q-7')
  expect(mount.textContent).toContain('retrieval_ks')
  expect(mount.querySelector('[role="status"]')?.textContent).toMatch(/随机种子 7.*重复次数 2/)
  await click('确认并运行')
  expect(submissions).toEqual([{ queue: true, preview_digest: preview.preview_digest, confirm_remote: false }])
})

it('presents the current status of the original Job after an uncertain response, without announcing another enqueue', async () => {
  const snapshot = { ...preview, remote_confirmation_required: false }
  const original = { ...job, status: 'cancelled' }
  const { onQueued, submissions } = await renderDraft({
    snapshot,
    finalize: vi.fn()
      .mockImplementationOnce(() => Response.json({}, { status: 503 }))
      .mockImplementationOnce(() => Response.json({ replayed: true, job: original, experiment: original.experiment })),
  })
  await click('检查配置')
  await click('确认并运行')
  expect(mount.querySelector('[role="alert"]')).not.toBeNull()
  await click('重试原提交')
  expect(submissions).toEqual(Array(2).fill({ queue: true, preview_digest: snapshot.preview_digest, confirm_remote: false }))
  expect(onQueued).not.toHaveBeenCalled()
  expect(mount.textContent).toMatch(/原任务.*job-a.*已取消/)
  expect(mount.textContent).not.toContain('评测已加入队列')
})

it('shows the terminal status without announcing a pending job when a new submission finishes immediately', async () => {
  await renderDraft({
    snapshot: { ...preview, remote_confirmation_required: false },
    finalize: () => Response.json({ replayed: false, job: { ...job, status: 'completed' }, experiment: job.experiment }),
  })
  await click('检查配置')
  await click('确认并运行')
  expect(mount.textContent).toMatch(/原任务.*job-a.*已完成/)
  expect(mount.textContent).not.toContain('评测已加入队列')
})

it('recovers a finalized draft from the server even when the system is no longer available', async () => {
  const { saves, submissions } = await renderDraft({
    systems: [],
    saved: { ...draft, finalized: true },
    snapshot: { ...preview, finalized: true, queue_requested: true, job: { ...job, status: 'cancelled' } },
  })
  expect(mount.textContent).toMatch(/原任务.*job-a.*已取消/)
  expect(mount.textContent).not.toContain('确认并运行')
  expect(saves).toEqual([])
  expect(submissions).toEqual([])
})

it('reruns only by an explicit new draft with the same custom settings and fresh preview and confirmation', async () => {
  const confirm = vi.fn(() => true)
  vi.stubGlobal('confirm', confirm)
  const custom = {
    case_ids: ['q-7'], seed: 7, repetitions: 2, adapter_overrides: { scorer: 'exact' },
    query_overrides: { generate_answer: false }, metric_overrides: { retrieval_ks: [2, 6] },
  }
  const copy = { ...draft, ...custom, draft_id: 'draft-b', draft_digest: 'sha256:' + 'd'.repeat(64) }
  const copiedPreview = { ...preview, draft_digest: copy.draft_digest, preview_digest: 'sha256:' + 'e'.repeat(64) }
  const { saves, submissions, onQueued } = await renderDraft({
    saved: { ...draft, ...custom, finalized: true },
    snapshot: { ...preview, finalized: true, queue_requested: true, job: { ...job, status: 'cancelled' } },
    save: () => Response.json(copy),
    copiedPreview,
  })
  expect(saves).toEqual([])
  await click('另开一次运行')
  expect(saves).toEqual([{
    mode: 'basic', dataset_release_id: 'release-a', system_id: 'worker', profile_id: 'worker',
    profile_version: '1.0.0', display_name: 'Trial', ...custom,
  }])
  expect(submissions).toEqual([])
  expect(mount.textContent).not.toContain('已取消')
  await click('确认并运行')
  expect(confirm).toHaveBeenCalledOnce()
  expect(submissions).toEqual([{ queue: true, preview_digest: copiedPreview.preview_digest, confirm_remote: true }])
  expect(onQueued).toHaveBeenCalledWith(job)
})

it('offers a clean form independent of the previously submitted draft', async () => {
  const { saves, submissions } = await renderDraft({
    saved: { ...draft, finalized: true, seed: 7, repetitions: 2, case_ids: ['q-7'] },
    snapshot: { ...preview, finalized: true, queue_requested: false },
  })
  expect(mount.textContent).toContain('未请求入队')
  await click('新建空白草稿')
  expect(mount.querySelector('input')?.value).toBe('')
  expect(button('确认并运行').disabled).toBe(true)
  const selector = mount.querySelector('select')
  if (!selector) throw new Error('Missing dataset picker')
  await act(async () => {
    selector.value = 'release:release-a'
    selector.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await click('检查配置')
  expect(saves).toHaveLength(1)
  expect(saves[0]).not.toHaveProperty('draft_id')
  expect(saves[0]).not.toHaveProperty('bundle_id')
  expect(saves[0]).toMatchObject({
    dataset_release_id: 'release-a', display_name: '', seed: 0, repetitions: 1, case_ids: null, metric_overrides: {},
  })
  expect(submissions).toEqual([])
})

it('reloads server settings following a conflicting save without silently opening another run', async () => {
  const { saves, submissions } = await renderDraft({
    save: () => Response.json({ detail: 'evaluation draft is already finalized' }, { status: 400 }),
  })
  await click('高级')
  await click('检查配置')
  expect(saves).toHaveLength(1)
  expect(saves[0]).toMatchObject({ draft_id: 'draft-a', mode: 'advanced' })
  expect(button('确认并运行').disabled).toBe(true)
  await click('重新加载草稿')
  expect(button('基础').getAttribute('aria-pressed')).toBe('true')
  expect(submissions).toEqual([])
})

it('explains an interrupted queue request and retries the original preview after consent', async () => {
  vi.stubGlobal('confirm', () => true)
  const { submissions, saves, onQueued } = await renderDraft({
    saved: { ...draft, finalized: true },
    snapshot: { ...preview, finalized: true, queue_requested: true },
  })
  expect(mount.textContent).toContain('尚未生成任务')
  await click('重试原提交')
  expect(saves).toEqual([])
  expect(submissions).toEqual([{ queue: true, preview_digest: preview.preview_digest, confirm_remote: true }])
  expect(onQueued).toHaveBeenCalledWith(job)
})
