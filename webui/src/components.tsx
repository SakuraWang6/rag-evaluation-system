import { AlertTriangle, Eye } from 'lucide-react'
import type {
  AggregateMetricV2,
  EvaluationMetricV2,
  MetricDescriptorV2,
  StageObservationV2,
} from './types'
import { observationPresentation } from './artifactPresentation'
import { useLocale } from './i18n/context'
import type { MessageKey } from './i18n'
import { Button, StatusBadge } from './components/primitives'

type Translate = (key: MessageKey, values?: Record<string, string | number>) => string

export function localizedProofReason(reason: string | null | undefined, t: Translate): string {
  if (!reason) return ''
  if (reason === 'canonical reverse mapping record is absent') return t('artifact.proof.reverseMappingAbsent')
  if (reason === 'unknown provenance could complete the Gold path within the MRR cutoff') return t('artifact.proof.unknownGoldPath')
  if (reason === 'unknown provenance could contain a Gold fragment within the cutoff') return t('artifact.proof.unknownGoldFragment')
  const extent = reason.match(/^canonical extent for (.+) is not exactly observable$/)
  if (extent) return t('artifact.proof.extentUnobservable', { objectId: extent[1] })
  const missingExecutions = reason.match(/^missing in (\d+) case executions$/)
  if (missingExecutions) return t('artifact.summary.missingExecutions', { count: Number(missingExecutions[1]) })
  const unavailableExecutions = reason.match(/^unavailable in (\d+) case executions$/)
  if (unavailableExecutions) return t('artifact.summary.unavailableExecutions', { count: Number(unavailableExecutions[1]) })
  if (reason === 'metric descriptors differ across case executions') return t('artifact.summary.descriptorMismatch')
  return reason
}

export function StateMark({ state }: { state: string }) {
  return <StatusBadge state={state} />
}

export function ArtifactMetricCell({
  metric,
  descriptor,
  descriptorConflict = false,
}: {
  metric: AggregateMetricV2 | EvaluationMetricV2
  descriptor: MetricDescriptorV2 | null
  descriptorConflict?: boolean
}) {
  const { formatPercent, t } = useLocale()
  const aggregate = 'case_count' in metric
  const observed = metric.status === 'observed' && metric.value !== null
  return (
    <div className={`metric metric--${observed ? 'value' : 'unavailable'}`}>
      <div className="metric__head">
        <span className={`stage stage--${descriptor?.stage ?? 'derived'}`}>{t(`metric.stage.${descriptor?.stage ?? 'derived'}` as MessageKey)}</span>
        <span>{metric.metric_id}</span>
      </div>
      <strong>{observed ? formatPercent(metric.value as number) : t('common.unavailable')}</strong>
      {aggregate
        ? <small>{t('artifact.metric.casesObserved', { observed: metric.observed_case_count, count: metric.case_count })}</small>
        : <small>{t('artifact.metric.provedBounds', { lower: metric.lower_bound.toFixed(3), upper: metric.upper_bound.toFixed(3) })}</small>}
      <small>{descriptor ? [
        t(`metric.stage.${descriptor.stage ?? 'derived'}` as MessageKey),
        descriptor.cutoff === null ? null : `@${descriptor.cutoff}`,
        t('artifact.metric.candidateCutoff', { value: descriptor.candidate_cutoff }),
        t('artifact.metric.rankedCutoff', { value: descriptor.ranked_cutoff }),
        t('artifact.metric.contextBudget', { value: descriptor.context_budget }),
        t('artifact.metric.scorer', { value: descriptor.scorer_version }),
      ].filter(Boolean).join(' · ') : t('artifact.metric.descriptorUnavailable')}</small>
      {descriptorConflict && <small>{t('artifact.metric.descriptorConflict')}</small>}
      {metric.reason && <small>{metric.reason.split('; ').map((reason) => localizedProofReason(reason, t)).join(' · ')}</small>}
    </div>
  )
}

export function StageObservationPanel({
  title,
  observation,
  onOpenSource,
}: {
  title: string
  observation: StageObservationV2
  onOpenSource?: (sourceObjectIds: string[]) => void
}) {
  const { t } = useLocale()
  const presentation = observationPresentation(observation)
  const scope = presentation.scope === 'complete'
    ? t('artifact.stage.scopeComplete')
    : presentation.scope === 'unknown'
      ? t('common.unknown')
      : presentation.scope.startsWith('verified-prefix:')
        ? t('artifact.stage.scopeVerifiedPrefix', { value: presentation.scope.split(':')[1] })
        : presentation.scope
  return (
    <section className={`evidence evidence--${observation.observation_status}`}>
      <header>
        <h4>{title}</h4>
        <span><StatusBadge state={presentation.status} /> · {scope}</span>
      </header>
      <p className="semantic-note">
        {t('artifact.stage.completeness', { value: t(`status.${observation.completeness}` as MessageKey) })}
        {observation.configured_cutoff === null ? '' : ` · ${t('artifact.stage.configuredCutoff', { value: observation.configured_cutoff })}`}
        {observation.proven_prefix_depth === null ? '' : ` · ${t('artifact.stage.provenPrefix', { value: observation.proven_prefix_depth })}`}
      </p>
      {observation.reason && <p className="semantic-note">{localizedProofReason(observation.reason, t)}</p>}
      {observation.observation_status === 'observed' && observation.items.length === 0 && (
        <p className="semantic-note">{t('evidence.emptyNote')}</p>
      )}
      {observation.items.map((item) => (
        <article className="evidence__item" key={`${item.native_rank}:${item.native_chunk_id}`}>
          <div className="evidence__rank">#{item.native_rank}</div>
          <div>
            <div className="evidence__meta">
              <code>{item.native_chunk_id}</code>
              <span>{item.runtime_score === null ? t('artifact.stage.scoreUnavailable') : t('evidence.score', { value: item.runtime_score.toFixed(4) })}</span>
              <span>{t('artifact.stage.provenanceEdges', { count: item.provenance_edge_ids.length })}</span>
              {!!item.presentation_source_object_ids?.length && onOpenSource && <Button className="evidence__source-action" variant="quiet" onClick={() => onOpenSource(item.presentation_source_object_ids ?? [])}><Eye size={13} />{t('artifact.source.locate')}</Button>}
            </div>
            <ObservationItemContent content={item.content ?? t('artifact.stage.contentUnavailable')} />
          </div>
        </article>
      ))}
    </section>
  )
}

function ObservationItemContent({ content }: { content: string }) {
  const { t } = useLocale()
  const previewLimit = 360
  if (content.length <= previewLimit) return <p>{content}</p>
  return <><p>{`${content.slice(0, previewLimit).trimEnd()}…`}</p><details className="evidence__full-content"><summary>{t('artifact.stage.showFullContent', { count: content.length })}</summary><p>{content}</p></details></>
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
