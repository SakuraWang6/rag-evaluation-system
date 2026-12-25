import { AlertTriangle } from 'lucide-react'
import type { MessageKey } from '../i18n'
import { useLocale } from '../i18n/context'
import { StatusBadge } from './primitives'

export function StateMark({ state }: { state: string }) {
  return <StatusBadge state={state} />
}

export function Empty({ children }: { children: string }) {
  return <div className="empty"><span>∅</span><p>{children}</p></div>
}

export function ErrorBanner({ message }: { message: string }) {
  const { t } = useLocale()
  const detail = unwrapApiError(message)
  const remediation = errorRemediation(detail)
  return <div className="error-banner" role="alert">
    <AlertTriangle size={18} />
    <div>
      <strong>{t(remediation.title)}</strong>
      <p>{t(remediation.action)}</p>
      {detail && <details><summary>{t('error.details')}</summary><pre>{detail}</pre></details>}
    </div>
  </div>
}

function unwrapApiError(message: string): string {
  try {
    const parsed = JSON.parse(message) as { detail?: unknown }
    if (typeof parsed.detail === 'string') return parsed.detail
  } catch { /* The platform can also return plain-text errors. */ }
  return message
}

export function errorRemediation(detail: string): { title: MessageKey; action: MessageKey } {
  const lower = detail.toLowerCase()
  // The request wrapper appends the endpoint to transport failures.  Match
  // authoring discovery before the broad “Failed to fetch” branch so the
  // person sees the operation that needs attention, not a misleading claim
  // that the entire Platform is offline.
  if (lower.includes('/targets/discover')) return { title: 'error.targetDiscoveryTitle', action: 'error.targetDiscoveryAction' }
  if (lower.includes('failed to fetch') || lower.includes('networkerror') || lower.includes('platform api')) return { title: 'error.platformTitle', action: 'error.platformAction' }
  if (lower.includes('docker') || lower.includes('orbstack')) return { title: 'error.dockerTitle', action: 'error.dockerAction' }
  if (lower.includes('ollama') || lower.includes('logical endpoint')) return { title: 'error.runtimeTitle', action: 'error.runtimeAction' }
  if (lower.includes('model') && (lower.includes('not found') || lower.includes('missing'))) return { title: 'error.modelTitle', action: 'error.modelAction' }
  if (lower.includes('formal dataset release')) return { title: 'error.datasetTitle', action: 'error.datasetAction' }
  if (lower.includes('zip') || lower.includes('symlink') || lower.includes('archive')) return { title: 'error.datasetTitle', action: 'error.datasetAction' }
  if (lower.includes('secret') || lower.includes('keychain') || lower.includes('credential')) return { title: 'error.secretTitle', action: 'error.secretAction' }
  if (lower.includes('timeout') || lower.includes('timed out')) return { title: 'error.timeoutTitle', action: 'error.timeoutAction' }
  if (lower.includes('worker') || lower.includes('handshake') || lower.includes('adapter')) return { title: 'error.connectionTitle', action: 'error.connectionAction' }
  return { title: 'error.genericTitle', action: 'error.genericAction' }
}
