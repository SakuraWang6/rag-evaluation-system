import { describe, expect, it } from 'vitest'

import type { FormalDocumentView } from '../types'
import {
  findDocumentBlockPageIndex,
  findDocumentEvidenceLocation,
  visibleDocumentPageIndexes,
} from './pagination'

describe('document pagination and evidence location', () => {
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
})
