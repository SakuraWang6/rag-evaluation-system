import { afterEach, describe, expect, it, vi } from 'vitest'

import { distinctAcceptedAnswers, downloadDocumentSource, findDocumentBlockPageIndex, findDocumentEvidenceLocation, loadNativeDocumentHtml, visibleDocumentPageIndexes } from './components/ProductPages'
import type { FormalDocumentView } from './types'

describe('formal answer presentation', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('hides accepted values that repeat the canonical answer after normalization', () => {
    expect(distinctAcceptedAnswers({
      canonical: '安全审计',
      accepted_values: [' 安全审计 ', '审计控制', '审计控制'],
    })).toEqual(['审计控制'])
  })

  it('excludes values matching any member of a canonical set', () => {
    expect(distinctAcceptedAnswers({
      canonical: ['HTTP', 'HTTPS'],
      accepted_values: ['http', 'ＨＴＴＰＳ', 'TLS'],
    })).toEqual(['TLS'])
  })

  it('resolves the first requested evidence ID to its exact cell in a large table', () => {
    const cells = Array.from({ length: 300 }, (_, index) => ({
      text: `cell ${index}`,
      row: Math.floor(index / 3),
      column: index % 3,
      row_span: 1,
      column_span: 1,
      object_ids: [`cell-${index}`],
    }))
    const blocks: FormalDocumentView['blocks'] = [
      {
        block_id: 'earlier-context',
        kind: 'paragraph',
        text: 'context',
        document_order: 1,
        object_ids: ['context-object'],
        cells: [],
        heading_level: null,
        page_break_before: false,
        list_level: null,
      },
      {
        block_id: 'large-table',
        kind: 'table',
        text: '',
        document_order: 2,
        // Canonical projections may repeat cell IDs on the enclosing table.
        object_ids: cells.flatMap((cell) => cell.object_ids),
        cells,
        heading_level: null,
        page_break_before: false,
        list_level: null,
      },
    ]

    expect(findDocumentEvidenceLocation(blocks, ['cell-298', 'context-object'])).toEqual({
      blockId: 'large-table',
      objectId: 'cell-298',
      targetRef: 'cell:large-table:99:1',
      kind: 'cell',
    })
  })

  it('falls back to a block while still respecting evidence ID order', () => {
    const blocks: FormalDocumentView['blocks'] = [
      {
        block_id: 'context-first-in-document',
        kind: 'paragraph',
        text: 'context',
        document_order: 1,
        object_ids: ['context-object'],
        cells: [],
        heading_level: null,
        page_break_before: false,
        list_level: null,
      },
      {
        block_id: 'primary-later-in-document',
        kind: 'paragraph',
        text: 'primary',
        document_order: 2,
        object_ids: ['primary-object'],
        cells: [],
        heading_level: null,
        page_break_before: false,
        list_level: null,
      },
    ]

    expect(findDocumentEvidenceLocation(blocks, ['primary-object', 'context-object'])).toMatchObject({
      blockId: 'primary-later-in-document',
      objectId: 'primary-object',
      kind: 'block',
    })
  })

  it('mounts only the active source page and its immediate neighbours', () => {
    expect(visibleDocumentPageIndexes(32, 18)).toEqual([17, 18, 19])
    expect(visibleDocumentPageIndexes(32, 0)).toEqual([0, 1])
    expect(visibleDocumentPageIndexes(32, 31)).toEqual([30, 31])
  })

  it('maps an evidence block to the source page that must be mounted', () => {
    const block = (blockId: string): FormalDocumentView['blocks'][number] => ({
      block_id: blockId,
      kind: 'paragraph',
      text: blockId,
      document_order: 1,
      object_ids: [],
      cells: [],
      heading_level: null,
      page_break_before: false,
      list_level: null,
    })
    const pages = [[block('page-1')], [block('page-2-target')], [block('page-3')]]

    expect(findDocumentBlockPageIndex(pages, 'page-2-target')).toBe(1)
    expect(findDocumentBlockPageIndex(pages, 'missing')).toBe(-1)
  })

  it('downloads the original document through a checked same-origin request', async () => {
    const click = vi.fn()
    const remove = vi.fn()
    const append = vi.fn()
    const revokeObjectURL = vi.fn()
    const link = { href: '', download: '', style: { display: '' }, click, remove }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, blob: vi.fn().mockResolvedValue({}) }))
    vi.stubGlobal('document', { createElement: vi.fn().mockReturnValue(link), body: { append } })
    vi.stubGlobal('URL', { createObjectURL: vi.fn().mockReturnValue('blob:source'), revokeObjectURL })
    vi.stubGlobal('window', { setTimeout: (callback: () => void) => { callback(); return 1 } })

    await downloadDocumentSource('/api/source', 'original.docx')

    expect(link).toMatchObject({ href: 'blob:source', download: 'original.docx', style: { display: 'none' } })
    expect(append).toHaveBeenCalledWith(link)
    expect(click).toHaveBeenCalledOnce()
    expect(remove).toHaveBeenCalledOnce()
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:source')
  })

  it('does not report a download when the source request fails', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404 }))

    await expect(downloadDocumentSource('/api/missing', 'missing.docx')).rejects.toThrow('download failed (404)')
  })

  it('rejects native document error pages instead of displaying them in the reader', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 422 }))

    await expect(loadNativeDocumentHtml('/api/document/native')).rejects.toThrow('native document failed (422)')
  })
})
