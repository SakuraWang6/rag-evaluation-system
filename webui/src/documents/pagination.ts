import type { FormalDocumentView } from '../types'

const documentPageBudget = 42

function documentBlockWeight(block: FormalDocumentView['blocks'][number]): number {
  if (block.kind === 'table') {
    const characters = block.cells.reduce((total, cell) => total + cell.text.length, 0)
    return Math.max(5, Math.ceil(characters / 260) + 3)
  }
  return Math.max(block.heading_level ? 2 : 1, Math.ceil(block.text.length / 180))
}

export function paginateDocumentBlocks(blocks: FormalDocumentView['blocks']): FormalDocumentView['blocks'][] {
  const pages: FormalDocumentView['blocks'][] = []
  let page: FormalDocumentView['blocks'] = []
  let weight = 0
  blocks.forEach((block) => {
    const blockWeight = documentBlockWeight(block)
    const startsNewPage = page.length > 0 && (
      block.page_break_before ||
      (block.heading_level === 1 && weight > 10) ||
      weight + blockWeight > documentPageBudget
    )
    if (startsNewPage) {
      pages.push(page)
      page = []
      weight = 0
    }
    page.push(block)
    weight += blockWeight
  })
  if (page.length > 0) pages.push(page)
  return pages
}

export type DocumentEvidenceLocation = {
  blockId: string
  objectId: string
  targetRef: string
  kind: 'cell' | 'block'
}

export const documentBlockRef = (blockId: string) => `block:${blockId}`
export const documentCellRef = (blockId: string, row: number, column: number) => `cell:${blockId}:${row}:${column}`

// Evidence IDs are ordered by importance (for example, required evidence
// before surrounding context). Resolve one ID at a time and prefer its exact
// cell over the enclosing table, even when that ID also appears on the table
// block. This avoids landing in the middle of a multi-screen table.
export function findDocumentEvidenceLocation(blocks: FormalDocumentView['blocks'], evidenceIds: readonly string[]): DocumentEvidenceLocation | null {
  for (const objectId of evidenceIds) {
    for (const block of blocks) {
      const cell = block.cells.find((item) => item.object_ids.includes(objectId))
      if (cell) {
        return {
          blockId: block.block_id,
          objectId,
          targetRef: documentCellRef(block.block_id, cell.row, cell.column),
          kind: 'cell',
        }
      }
    }
    const block = blocks.find((item) => item.object_ids.includes(objectId))
    if (block) {
      return {
        blockId: block.block_id,
        objectId,
        targetRef: documentBlockRef(block.block_id),
        kind: 'block',
      }
    }
  }
  return null
}

export function findDocumentBlockPageIndex(pages: FormalDocumentView['blocks'][], blockId: string): number {
  return pages.findIndex((page) => page.some((block) => block.block_id === blockId))
}

// Keep the source reader bounded even for very large documents.  The active
// page and its immediate neighbours preserve reading context without mounting
// every table cell in the document at once.
export function visibleDocumentPageIndexes(pageCount: number, activePageIndex: number, radius = 1): number[] {
  if (pageCount <= 0) return []
  const active = Math.min(pageCount - 1, Math.max(0, activePageIndex))
  const start = Math.max(0, active - Math.max(0, radius))
  const end = Math.min(pageCount - 1, active + Math.max(0, radius))
  return Array.from({ length: end - start + 1 }, (_, offset) => start + offset)
}
