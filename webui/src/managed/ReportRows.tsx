import { Fragment, useMemo, useState, type ReactNode } from 'react'
import { ChevronFirst, ChevronLast, ChevronLeft, ChevronRight, Search } from 'lucide-react'
import { useCopy } from './shared'

const pageSize = 16

export function reportPage<T>(rows: T[], requested: number) {
  const pages = Math.max(1, Math.ceil(rows.length / pageSize))
  const page = Math.min(pages, Math.max(1, requested))
  const start = (page - 1) * pageSize
  return { page, pages, start, items: rows.slice(start, start + pageSize) }
}

/** Search the complete authorized index. Only the current page becomes DOM. */
export function ReportRows<T>({ rows, kind, matches, children }: {
  rows: T[]; kind: 'byDoc' | 'evidence'; matches: (row: T, query: string) => boolean
  children: (items: T[]) => ReactNode
}) {
  const { m, formatNumber } = useCopy()
  const [filter, find] = useState('')
  const [requested, go] = useState(1)
  const query = filter.toLowerCase().trim()
  const results = useMemo(() => query ? rows.filter(row => matches(row, query)) : rows, [matches, rows, query])
  const { page, pages, start, items } = reportPage(results, requested)
  const placeholder = m(kind === 'byDoc' ? 'filterDoc' : 'filter')
  return <>
    {(kind === 'evidence' || rows.length > pageSize) && <label className="search"><Search size={16} />
      <input type="search" aria-label={placeholder} autoComplete="off" spellCheck={false}
        placeholder={placeholder} value={filter} onChange={event => { find(event.target.value); go(1) }} />
    </label>}
    {rows.length > pageSize && results.length > 0 && <nav className="report-pages" aria-label={m(kind)}>
      <small aria-live="polite">{formatNumber(start + 1)}–{formatNumber(start + items.length)} / {formatNumber(results.length)}</small>
      {pages > 1 && <div>
        <button type="button" aria-label={m('firstPage')} disabled={page === 1} onClick={() => go(1)}><ChevronFirst size={16} /></button>
        <button type="button" aria-label={m('previousPage')} disabled={page === 1} onClick={() => go(page - 1)}><ChevronLeft size={16} /></button>
        <label>
          <input key={page} type="number" aria-label={m('goToPage')} min={1} max={pages} defaultValue={page}
            onKeyDown={event => { if (event.key === 'Enter') event.currentTarget.blur() }}
            onBlur={event => {
              const value = event.currentTarget.valueAsNumber
              if (Number.isInteger(value) && value >= 1 && value <= pages) go(value)
              else event.currentTarget.value = String(page)
            }} />
          / {pages}
        </label>
        <button type="button" aria-label={m('nextPage')} disabled={page === pages} onClick={() => go(page + 1)}><ChevronRight size={16} /></button>
        <button type="button" aria-label={m('lastPage')} disabled={page === pages} onClick={() => go(pages)}><ChevronLast size={16} /></button>
      </div>}
    </nav>}
    {items.length ? <Fragment key={page + '-' + query}>{children(items)}</Fragment>
      : <p role="status">{m(query ? 'noMatches' : 'empty')}</p>}
  </>
}
