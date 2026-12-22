import { useEffect, useId, useRef } from 'react'
import type { ButtonHTMLAttributes, HTMLAttributes, ReactNode } from 'react'
import { AlertTriangle, Check, CircleDashed, Minus, X } from 'lucide-react'
import { localizeEnumKey } from '../i18n'
import { useLocale } from '../i18n/context'

export function Button({ className = '', variant = 'secondary', children, ...props }: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: 'primary' | 'secondary' | 'quiet' }) {
  return <button className={`button button--${variant} ${className}`.trim()} {...props}>{children}</button>
}

export function IconButton({ className = '', label, children, ...props }: ButtonHTMLAttributes<HTMLButtonElement> & { label: string }) {
  return <button className={`icon-button ${className}`.trim()} aria-label={label} title={label} {...props}>{children}</button>
}

export function SegmentedControl<T extends string>({ label, value, options, onChange }: { label: string; value: T; options: Array<{ value: T; label: string }>; onChange: (value: T) => void }) {
  return <div className="segmented-control" aria-label={label} role="group">
    {options.map((option) => <button key={option.value} type="button" className={value === option.value ? 'segmented-control__item segmented-control__item--active' : 'segmented-control__item'} aria-pressed={value === option.value} onClick={() => onChange(option.value)}>{option.label}</button>)}
  </div>
}

type StatusTone = 'success' | 'warning' | 'error' | 'review' | 'unavailable' | 'neutral'

const toneForStatus = (value: string): StatusTone => {
  const normalized = value.toLowerCase()
  if (['completed', 'observed', 'ok', 'passed', 'healthy', 'comparable', 'complete', 'correct', 'supported', 'reachable', 'approved', 'reviewed', 'frozen'].includes(normalized)) return 'success'
  if (['timeout', 'interrupted', 'cancelling', 'not_tested', 'not_checked', 'partial', 'truncated', 'draft', 'proposed', 'completed_with_errors'].includes(normalized)) return 'warning'
  if (['failed', 'incorrect', 'connection_error', 'error', 'system_error', 'unreachable', 'rejected', 'invalidated', 'invalid', 'parser_index_loss', 'retrieval_loss', 'ranking_loss', 'context_loss', 'generation_failure'].includes(normalized)) return 'error'
  if (normalized === 'needs_review') return 'review'
  if (['unavailable', 'not_applicable', 'unsupported', 'missing', 'superseded', 'model_unavailable', 'unobserved', 'corrupted', 'not_configured', 'unobservable'].includes(normalized)) return 'unavailable'
  return 'neutral'
}

const iconForTone = (tone: StatusTone) => {
  if (tone === 'success') return <Check aria-hidden="true" size={13} />
  if (tone === 'warning') return <AlertTriangle aria-hidden="true" size={13} />
  if (tone === 'error') return <X aria-hidden="true" size={13} />
  if (tone === 'unavailable') return <Minus aria-hidden="true" size={13} />
  return <CircleDashed aria-hidden="true" size={13} />
}

export function StatusBadge({ state, className = '' }: { state: string; className?: string }) {
  const { t } = useLocale()
  const normalized = state.toLowerCase()
  const presentationStatus = ({ passed: 'healthy', failed: 'connection_error', not_tested: 'not_checked' } as Record<string, string>)[normalized] ?? normalized
  const key = localizeEnumKey(presentationStatus)
  const tone = toneForStatus(presentationStatus)
  return <span className={`status-badge status-badge--${tone} ${className}`.trim()} data-status={state}>{iconForTone(tone)}<span>{key ? t(key) : state.replaceAll('_', ' ')}</span></span>
}

export function Surface({ children, className = '', tone = 'grouped' }: HTMLAttributes<HTMLElement> & { tone?: 'grouped' | 'inset' | 'selected' | 'inspector' | 'popover' }) {
  return <section className={`surface surface--${tone} ${className}`.trim()}>{children}</section>
}

const modalStack: HTMLElement[] = []
let modalBodyOverflow: string | null = null

export function Modal({ title, eyebrow, closeLabel, onClose, children, className = '' }: { title: string; eyebrow?: string; closeLabel: string; onClose: () => void; children: ReactNode; className?: string }) {
  const titleId = useId()
  const dialogRef = useRef<HTMLElement>(null)
  const onCloseRef = useRef(onClose)

  useEffect(() => { onCloseRef.current = onClose }, [onClose])
  useEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return
    const returnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const obscured: Array<{ element: HTMLElement; hadInert: boolean; ariaHidden: string | null }> = []
    let branch: HTMLElement | null = dialog.parentElement
    while (branch?.parentElement) {
      const parent = branch.parentElement
      for (const sibling of Array.from(parent.children)) {
        if (sibling === branch || !(sibling instanceof HTMLElement)) continue
        obscured.push({ element: sibling, hadInert: sibling.hasAttribute('inert'), ariaHidden: sibling.getAttribute('aria-hidden') })
        sibling.setAttribute('inert', '')
        sibling.setAttribute('aria-hidden', 'true')
      }
      branch = parent === document.body ? null : parent
    }
    const focusableElements = () => Array.from(dialog.querySelectorAll<HTMLElement>('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])'))
      .filter((element) => !element.hidden && element.getAttribute('aria-hidden') !== 'true')
    const handleKeyDown = (event: KeyboardEvent) => {
      if (modalStack[modalStack.length - 1] !== dialog) return
      if (event.key === 'Escape') {
        event.preventDefault()
        onCloseRef.current()
        return
      }
      if (event.key !== 'Tab') return
      const focusable = focusableElements()
      if (!focusable.length) {
        event.preventDefault()
        dialog.focus()
        return
      }
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
        event.preventDefault()
        first.focus()
      }
    }
    if (modalStack.length === 0) modalBodyOverflow = document.body.style.overflow
    modalStack.push(dialog)
    document.body.style.overflow = 'hidden'
    document.addEventListener('keydown', handleKeyDown)
    ;(focusableElements()[0] ?? dialog).focus({ preventScroll: true })
    return () => {
      const stackIndex = modalStack.lastIndexOf(dialog)
      if (stackIndex >= 0) modalStack.splice(stackIndex, 1)
      if (modalStack.length === 0) {
        document.body.style.overflow = modalBodyOverflow ?? ''
        modalBodyOverflow = null
      } else {
        document.body.style.overflow = 'hidden'
      }
      document.removeEventListener('keydown', handleKeyDown)
      for (const { element, hadInert, ariaHidden } of obscured.reverse()) {
        if (!hadInert) element.removeAttribute('inert')
        if (ariaHidden === null) element.removeAttribute('aria-hidden')
        else element.setAttribute('aria-hidden', ariaHidden)
      }
      if (returnFocus?.isConnected) returnFocus.focus({ preventScroll: true })
    }
  }, [])

  return <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose() }}>
    <section ref={dialogRef} tabIndex={-1} className={`modal ${className}`.trim()} role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <header className="modal__header">
        <div className="modal__heading">
          {eyebrow && <span className="modal__eyebrow">{eyebrow}</span>}
          <h2 id={titleId}>{title}</h2>
        </div>
        <IconButton label={closeLabel} onClick={onClose}><X size={16} /></IconButton>
      </header>
      <div className="modal__body">{children}</div>
    </section>
  </div>
}

export function InspectorSection({ title, action, children, className = '' }: { title: string; action?: ReactNode; children: ReactNode; className?: string }) {
  return <section className={`inspector-section ${className}`.trim()}><header><h3>{title}</h3>{action}</header><div>{children}</div></section>
}

export function DisclosureSection({ title, children, open = false, className = '' }: { title: string; children: ReactNode; open?: boolean; className?: string }) {
  return <details className={`disclosure-section ${className}`.trim()} open={open}><summary>{title}</summary><div>{children}</div></details>
}

export function DataTable({ children, className = '' }: { children: ReactNode; className?: string }) {
  return <div className={`data-table ${className}`.trim()}><table>{children}</table></div>
}
