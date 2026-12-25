import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeft, ChevronLeft, ChevronRight, Download, ListTree } from 'lucide-react'

import { ErrorBanner } from '../components/feedback'
import { Button, SegmentedControl } from '../components/primitives'
import { useLocale } from '../i18n/context'
import type { FormalDocumentView } from '../types'
import {
  documentBlockRef,
  documentCellRef,
  findDocumentBlockPageIndex,
  findDocumentEvidenceLocation,
  paginateDocumentBlocks,
  visibleDocumentPageIndexes,
  type DocumentEvidenceLocation,
} from './pagination'
import { downloadDocumentSource, loadNativeDocumentHtml } from './source'

export type EvidenceHighlightGroup = {
  id: string
  label: string
  tone: 'required' | 'context' | 'near-miss' | 'negative'
  objectIds: string[]
}

export function FormalDocumentViewer({ view, evidenceIds, highlightGroups = [], onBack, sourceUrl, nativeUrl }: { view: FormalDocumentView; evidenceIds: string[]; highlightGroups?: EvidenceHighlightGroup[]; onBack: () => void; sourceUrl: string; nativeUrl: string }) {
  const { t } = useLocale()
  // Opening from a question should take the reviewer directly to the
  // highlighted evidence. The Word-faithful layout remains available as an
  // explicit reading mode rather than delaying or obscuring that location.
  const [viewMode, setViewMode] = useState<'native' | 'evidence'>('evidence')
  const [nativeFailed, setNativeFailed] = useState(false)
  const [nativeHtml, setNativeHtml] = useState<string | null>(null)
  const [nativeLoading, setNativeLoading] = useState(false)
  const [downloadState, setDownloadState] = useState<'idle' | 'downloading' | 'started' | 'failed'>('idle')
  const [toolbarHeight, setToolbarHeight] = useState(0)
  const evidenceSet = useMemo(() => new Set(evidenceIds), [evidenceIds])
  const highlightTone = (ids: string[]) => highlightGroups.find((group) => ids.some((id) => group.objectIds.includes(id)))?.tone ?? (isHighlighted(ids) ? 'required' : null)
  const readableBlocks = useMemo(() => view.blocks.filter((block) => block.kind !== 'figure'), [view.blocks])
  const pages = useMemo(() => paginateDocumentBlocks(readableBlocks), [readableBlocks])
  const headings = useMemo(() => readableBlocks.filter((block) => block.kind === 'heading' && block.text.trim()), [readableBlocks])
  const initialEvidenceLocation = useMemo(() => findDocumentEvidenceLocation(readableBlocks, evidenceIds), [evidenceIds, readableBlocks])
  const initialEvidencePage = initialEvidenceLocation ? findDocumentBlockPageIndex(pages, initialEvidenceLocation.blockId) : 0
  const [activePageIndex, setActivePageIndex] = useState(Math.max(0, initialEvidencePage))
  const [scrollRequest, setScrollRequest] = useState<{ sequence: number; pageIndex: number; location: DocumentEvidenceLocation | null } | null>(null)
  const scrollSequence = useRef(0)
  const toolbarRef = useRef<HTMLElement | null>(null)
  const blockRefs = useRef<Record<string, HTMLElement | null>>({})
  const evidenceRefs = useRef<Record<string, HTMLElement | null>>({})
  const pageRefs = useRef<Record<number, HTMLElement | null>>({})
  const visiblePageIndexes = useMemo(() => visibleDocumentPageIndexes(pages.length, activePageIndex), [activePageIndex, pages.length])
  useEffect(() => {
    setActivePageIndex((current) => pages.length === 0 ? 0 : Math.min(current, pages.length - 1))
  }, [pages.length, view.document_id])
  useEffect(() => {
    const toolbar = toolbarRef.current
    if (!toolbar) return
    const measure = () => setToolbarHeight(toolbar.getBoundingClientRect().height)
    measure()
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure)
      return () => window.removeEventListener('resize', measure)
    }
    const observer = new ResizeObserver(measure)
    observer.observe(toolbar)
    return () => observer.disconnect()
  }, [])
  const queueDocumentScroll = useCallback((pageIndex: number, location: DocumentEvidenceLocation | null) => {
    if (pageIndex < 0 || pageIndex >= pages.length) return
    scrollSequence.current += 1
    setActivePageIndex(pageIndex)
    setScrollRequest({ sequence: scrollSequence.current, pageIndex, location })
  }, [pages.length])
  const scrollToObjects = useCallback((objectIds: readonly string[]) => {
    const location = findDocumentEvidenceLocation(readableBlocks, objectIds)
    if (!location) return
    queueDocumentScroll(findDocumentBlockPageIndex(pages, location.blockId), location)
  }, [pages, queueDocumentScroll, readableBlocks])
  useEffect(() => {
    if (viewMode !== 'evidence') return
    const timer = window.setTimeout(() => scrollToObjects(evidenceIds), 0)
    return () => window.clearTimeout(timer)
  }, [evidenceIds, scrollToObjects, viewMode])
  useEffect(() => {
    if (viewMode !== 'evidence' || !scrollRequest) return
    const timer = window.setTimeout(() => {
      const target = scrollRequest.location
        ? evidenceRefs.current[scrollRequest.location.targetRef] ?? blockRefs.current[scrollRequest.location.blockId]
        : pageRefs.current[scrollRequest.pageIndex]
      target?.scrollIntoView({ block: scrollRequest.location ? 'center' : 'start', behavior: 'smooth' })
    }, 0)
    return () => window.clearTimeout(timer)
  }, [scrollRequest, viewMode])
  useEffect(() => {
    if (viewMode !== 'native' || nativeHtml || nativeFailed) return
    let active = true
    setNativeLoading(true)
    void loadNativeDocumentHtml(nativeUrl)
      .then((html) => { if (active) setNativeHtml(html) })
      .catch(() => { if (active) setNativeFailed(true) })
      .finally(() => { if (active) setNativeLoading(false) })
    return () => { active = false }
  }, [nativeFailed, nativeHtml, nativeUrl, viewMode])
  const isHighlighted = (ids: string[]) => ids.some((id) => evidenceSet.has(id))
  const groupedRows = (block: FormalDocumentView['blocks'][number]) => {
    const rows = new Map<number, FormalDocumentView['blocks'][number]['cells']>()
    block.cells.forEach((cell) => rows.set(cell.row, [...(rows.get(cell.row) ?? []), cell]))
    return [...rows.entries()].sort(([left], [right]) => left - right)
  }
  const scrollToBlock = (blockId: string) => {
    const pageIndex = findDocumentBlockPageIndex(pages, blockId)
    if (pageIndex < 0) return
    queueDocumentScroll(pageIndex, {
      blockId,
      objectId: '',
      targetRef: documentBlockRef(blockId),
      kind: 'block',
    })
  }
  const downloadOriginal = async () => {
    if (downloadState === 'downloading') return
    setDownloadState('downloading')
    try {
      await downloadDocumentSource(sourceUrl, view.filename)
      setDownloadState('started')
    } catch {
      setDownloadState('failed')
    }
  }
  const renderBlock = (block: FormalDocumentView['blocks'][number]) => {
    const highlighted = isHighlighted(block.object_ids)
    const tone = highlightTone(block.object_ids)
    const baseClass = `formal-document-block formal-document-block--${block.kind}${highlighted ? ' formal-document-block--highlighted' : ''}${tone ? ` formal-document-block--${tone}` : ''}`
    if (block.kind === 'table' && block.cells.length > 0) {
      const rows = groupedRows(block)
      const [header, ...body] = rows
      const renderCell = (cell: FormalDocumentView['blocks'][number]['cells'][number], row: number, headerCell = false) => {
        const Cell = headerCell ? 'th' : 'td'
        const cellTone = highlightTone(cell.object_ids)
        const targetRef = documentCellRef(block.block_id, cell.row, cell.column)
        return <Cell key={`${row}-${cell.column}-${cell.object_ids[0]}`} ref={(node) => { evidenceRefs.current[targetRef] = node }} rowSpan={cell.row_span} colSpan={cell.column_span} className={isHighlighted(cell.object_ids) ? `formal-document-cell--highlighted${cellTone ? ` formal-document-cell--${cellTone}` : ''}` : ''}>{cell.text || t('common.none')}</Cell>
      }
      const targetRef = documentBlockRef(block.block_id)
      return <article key={block.block_id} ref={(node) => { blockRefs.current[block.block_id] = node; evidenceRefs.current[targetRef] = node }} className={`${baseClass} formal-document-block--table`}><div className="formal-document-table"><table>{rows.length > 1 && <thead><tr>{header[1].sort((left, right) => left.column - right.column).map((cell) => renderCell(cell, header[0], true))}</tr></thead>}<tbody>{(rows.length > 1 ? body : rows).map(([row, cells]) => <tr key={row}>{cells.sort((left, right) => left.column - right.column).map((cell) => renderCell(cell, row))}</tr>)}</tbody></table></div></article>
    }
    if (block.kind === 'heading') {
      const level = Math.min(6, Math.max(1, block.heading_level ?? 2))
      const Heading = level === 1 ? 'h1' : level === 2 ? 'h2' : level === 3 ? 'h3' : level === 4 ? 'h4' : level === 5 ? 'h5' : 'h6'
      const targetRef = documentBlockRef(block.block_id)
      return <article key={block.block_id} ref={(node) => { blockRefs.current[block.block_id] = node; evidenceRefs.current[targetRef] = node }} className={`${baseClass} formal-document-block--heading-level-${level}`}><Heading>{block.text || t('common.none')}</Heading></article>
    }
    const isListItem = block.kind === 'list_item' || block.list_level !== null && block.list_level !== undefined
    const targetRef = documentBlockRef(block.block_id)
    return <article key={block.block_id} ref={(node) => { blockRefs.current[block.block_id] = node; evidenceRefs.current[targetRef] = node }} className={baseClass}><p className={`${block.kind === 'caption' ? 'formal-document-caption ' : ''}${isListItem ? 'formal-document-list-item' : ''}`}>{isListItem && <span className="formal-document-list-marker" aria-hidden="true">•</span>}{block.text || t('common.none')}</p></article>
  }
  return <div className="formal-document-viewer">
    <header ref={toolbarRef} className="formal-document-toolbar">
      <Button variant="quiet" onClick={onBack}><ArrowLeft size={15} />{t('product.datasets.backToQuestions')}</Button>
      <div><b>{t('product.datasets.documentViewTitle')}</b><small>{view.filename}</small></div>
      <SegmentedControl label={t('product.datasets.documentViewMode')} value={viewMode} options={[{ value: 'native', label: t('product.datasets.documentNativeMode') }, { value: 'evidence', label: t('product.datasets.documentEvidenceMode') }]} onChange={setViewMode} />
      <div className={`formal-document-download-control formal-document-download-control--${downloadState}`}>
        <Button type="button" variant="quiet" disabled={downloadState === 'downloading'} onClick={() => void downloadOriginal()}><Download size={14} aria-hidden="true" />{downloadState === 'downloading' ? t('product.datasets.downloadingOriginal') : t('product.datasets.downloadOriginal')}</Button>
        {downloadState !== 'idle' && downloadState !== 'downloading' && <small role="status">{downloadState === 'started' ? t('product.datasets.downloadStarted') : t('product.datasets.downloadFailed')}</small>}
      </div>
    </header>
    {viewMode === 'evidence' && highlightGroups.length > 0 && <nav className="formal-evidence-map" aria-label={t('product.authoring.evidenceMap')}>{highlightGroups.map((group) => <button type="button" className={`formal-evidence-map__item formal-evidence-map__item--${group.tone}`} key={group.id} onClick={() => scrollToObjects(group.objectIds)}><span />{group.label}<small>{group.objectIds.length}</small></button>)}</nav>}
    {viewMode === 'native' && !nativeFailed
      ? <section className="formal-native-document"><div className="formal-native-document__caption"><span>{t('product.datasets.documentNativeHint')}</span><span>{t('product.datasets.documentNativePagination')}</span></div>{nativeLoading || !nativeHtml ? <div className="formal-loading"><span className="loading__bar" /><p>{t('product.datasets.loadingDocument')}</p></div> : <iframe title={view.filename} srcDoc={nativeHtml} />}</section>
      : <>
        {nativeFailed && viewMode === 'native' && <div className="formal-document-native-error"><ErrorBanner message={t('product.datasets.documentNativeUnavailable')} /><Button variant="quiet" onClick={() => { setNativeFailed(false); setViewMode('evidence') }}>{t('product.datasets.documentEvidenceMode')}</Button></div>}
        <div className="formal-document-layout">
          <aside className="formal-document-outline" aria-label={t('product.datasets.documentOutline')}>
            <div className="formal-document-outline__title"><ListTree size={15} />{t('product.datasets.documentOutline')}</div>
            {headings.length === 0
              ? <p className="formal-document-outline__empty">{t('product.datasets.documentOutlineEmpty')}</p>
              : <nav>{headings.map((heading, index) => <button type="button" key={heading.block_id} className={`formal-document-outline__item formal-document-outline__item--level-${Math.min(6, Math.max(1, heading.heading_level ?? 2))}`} onClick={() => scrollToBlock(heading.block_id)}><span>{String(index + 1).padStart(2, '0')}</span><b>{heading.text}</b></button>)}</nav>}
          </aside>
          <main className="formal-document-pages">
            {readableBlocks.length === 0 && <p className="field-note">{t('product.datasets.documentEmpty')}</p>}
            {pages.length > 0 && <nav className="formal-document-page-navigation" style={{ top: toolbarHeight }} aria-label={t('product.datasets.documentPageNavigation')}>
              <Button variant="quiet" disabled={activePageIndex <= 0} onClick={() => queueDocumentScroll(activePageIndex - 1, null)}><ChevronLeft size={15} />{t('product.datasets.previousPage')}</Button>
              <span className="formal-document-page-count" aria-live="polite">{t('product.datasets.documentPage', { current: activePageIndex + 1, total: pages.length })}</span>
              <Button variant="quiet" disabled={activePageIndex >= pages.length - 1} onClick={() => queueDocumentScroll(activePageIndex + 1, null)}>{t('product.datasets.nextPage')}<ChevronRight size={15} /></Button>
            </nav>}
            {visiblePageIndexes.map((pageIndex) => {
              const page = pages[pageIndex]
              return <section ref={(node) => { pageRefs.current[pageIndex] = node }} className={`formal-document-page${pageIndex === activePageIndex ? ' formal-document-page--active' : ''}`} key={`${view.document_id}-page-${pageIndex}`}>
                <div className="formal-document-page__meta"><span>{view.filename}</span><span>{t('product.datasets.documentPage', { current: pageIndex + 1, total: pages.length })}</span></div>
                <div className="formal-document-page__body">{page.map(renderBlock)}</div>
                <footer className="formal-document-page__footer">{pageIndex + 1} / {pages.length}</footer>
              </section>
            })}
          </main>
        </div>
      </>}
  </div>
}
