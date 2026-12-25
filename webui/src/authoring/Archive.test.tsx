// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { localeStorageKey } from '../i18n'
import { LocaleProvider } from '../i18n/LocaleProvider'
import type { AuthoringDataset } from '../types'
import { ProductDatasetsPage } from './DatasetsPage'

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

async function render(state: AuthoringDataset['state']) {
  const date = '2026-09-01T00:00:00Z'
  const workspace: AuthoringDataset = {
    authoring_dataset_id: 'paper', state, created_at: date, updated_at: date,
    source: { original_filename: 'paper.docx', sha256: '1'.repeat(64), size_bytes: 1 },
    document_id: 'doc', canonical_digest: null, analysis: {}, failure: null,
    formal_release_ids: ['published'],
  }
  await act(async () => {
    root.render(<LocaleProvider><ProductDatasetsPage
      formalDatasets={{ releases: [] }} authoringDatasets={[workspace]}
      refresh={async () => {}} refreshAuthoring={async () => [workspace]}
      authoringReconciling={[]} authoringCatalogError="" authoringJobs={{}}
      observeAuthoringJobs={() => {}} setForegroundAuthoringDataset={() => {}}
    /></LocaleProvider>)
  })
}

it('warns about losing ledger rebuild and protects published data on cancel', async () => {
  const confirm = vi.fn(() => false)
  const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => Response.json([]))
  vi.stubGlobal('confirm', confirm)
  vi.stubGlobal('fetch', fetch)
  await render('archived')
  await act(async () => {
    mount.querySelector<HTMLButtonElement>('.dataset-row button')!.click()
  })
  expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/paper\.docx.*重建.*正式版本/))
  expect(fetch.mock.calls.some(([, init]) => init?.method === 'DELETE')).toBe(false)
})


it('offers archive without opening the released workspace for editing', async () => {
  await render('formal_released')
  const actions = Array.from(mount.querySelectorAll('.dataset-row button'), button => button.textContent)
  expect(actions).toEqual(['收起工作区'])
})
