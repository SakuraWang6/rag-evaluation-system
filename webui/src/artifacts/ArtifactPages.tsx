import { useEffect, useMemo, useRef, useState } from 'react'
import { Archive, ArrowLeft, ArrowRight, CheckCircle2, Eye, GitCompareArrows, ShieldCheck } from 'lucide-react'

import { api } from '../api'
import { reasonLabels, ReviewPanels, SupportCoverage } from './ReviewPanels'
import { useCaseReviews } from './useCaseReviews'
import { resolveMetricDescriptor } from './presentation'
import { ArtifactMetricCell, localizedProofReason, StageObservationPanel } from './metrics'
import { Empty, ErrorBanner, StateMark } from '../components/feedback'
import { localizeEnumKey, type MessageKey } from '../i18n'
import { useLocale } from '../i18n/context'
import type {
  AnswerSupportReviewDecision,
  ArtifactCaseIndexViewV2,
  ArtifactCaseViewV2,
  ArtifactOverviewV2,
  CaseReviewDecision,
  CaseReviewOverlay,
  ComparisonResponse,
  FormalDocumentView,
  RunArtifactCaseV2,
  RunCaseIndexEntryV2,
  RunRecordViewV2,
  RunReviewSummary,
} from '../types'
import { Button, Modal, StatusBadge, Surface } from '../components/primitives'
import { FormalDocumentViewer } from '../documents/FormalDocumentViewer'

type ResultPage = 'runs' | 'cases' | 'run-detail'
type Go = (page: ResultPage, params?: Record<string, string>) => void
type Translate = (key: MessageKey, values?: Record<string, string | number>) => string
type ReviewDecision = CaseReviewDecision | AnswerSupportReviewDecision

const displayRunTitle = (run: Pick<RunRecordViewV2, 'display_name' | 'experiment_id'>) =>
  run.display_name?.trim() || run.experiment_id

export function resolveCasesRunId(runs: ReadonlyArray<Pick<RunRecordViewV2, 'run_id'>>, requestedRunId: string): string {
  return requestedRunId && runs.some((run) => run.run_id === requestedRunId)
    ? requestedRunId
    : runs[0]?.run_id ?? ''
}

const enumLabel = (value: string, t: Translate) => {
  const key = localizeEnumKey(value)
  return key ? t(key) : value.replaceAll('_', ' ')
}

const latestBySource = <T extends ReviewDecision>(history: T[], source: T['source']): T | null =>
  [...history].reverse().find((item) => item.source === source) ?? null

function ResultPageIntro({ title, description, actions }: { title: string; description: string; actions?: React.ReactNode }) {
  return <header className="page-intro"><div><h1>{title}</h1><p>{description}</p></div>{actions}</header>
}

function AvailabilityNotice({ value }: { value: Pick<ArtifactOverviewV2, 'availability' | 'reason' | 'artifact_contract_version'> }) {
  const { t } = useLocale()
  if (value.availability === 'available') return null
  return <div className="error-banner" role="status"><Archive size={18} /><div><strong>{t('artifact.availability.corrupted')}</strong><p>{value.reason}</p><small>{t('artifact.availability.contract', { version: value.artifact_contract_version })}</small></div></div>
}

function localizedRuleReason(reason: string | null, t: Translate): string {
  if (!reason) return t('artifact.case.persistedJudgment')
  const keys: Record<string, MessageKey> = {
    'exact normalized text matched': 'artifact.reason.exactText',
    'unambiguous answer statement matched': 'artifact.reason.unambiguousText',
    'text contains a gold value but is not exact-normalized': 'artifact.reason.containsGold',
    'text semantic equivalence requires LLM or human adjudication': 'artifact.reason.semanticReview',
    'answer is empty': 'artifact.reason.emptyAnswer',
    'deterministic abstention matched': 'artifact.reason.abstentionMatched',
    'answer did not abstain': 'artifact.reason.abstentionFailed',
    'unambiguous numeric value and unit matched': 'artifact.reason.numericMatched',
    'numeric answer has no parseable value': 'artifact.reason.numericMissing',
    'numeric value did not match': 'artifact.reason.numericMismatch',
  }
  return keys[reason] ? t(keys[reason]) : reason
}

function localizedFailureReason(kind: string | undefined, fallback: string | undefined, t: Translate): string {
  const keys: Record<string, MessageKey> = {
    PARSER_INDEX_LOSS: 'artifact.failure.parserIndex',
    RETRIEVAL_LOSS: 'artifact.failure.retrieval',
    RANKING_LOSS: 'artifact.failure.ranking',
    CONTEXT_LOSS: 'artifact.failure.context',
    GENERATION_FAILURE: 'artifact.failure.generation',
    UNOBSERVABLE: 'artifact.failure.unobservable',
  }
  return kind && keys[kind] ? t(keys[kind]) : fallback ?? t('artifact.failure.none')
}

function localizedEligibilityReason(reason: string, t: Translate): string {
  const unavailable = reason.match(/^case (.+) repetition (\d+) has unavailable (.+)$/)
  if (unavailable) return t('artifact.run.reasonUnavailableMetric', { caseId: unavailable[1], repetition: Number(unavailable[2]), metricId: unavailable[3] })
  const missing = reason.match(/^case (.+) repetition (\d+) has no persisted (.+)$/)
  if (missing) return t('artifact.run.reasonMissingMetric', { caseId: missing[1], repetition: Number(missing[2]), metricId: missing[3] })
  const descriptors = reason.match(/^core metric (.+) has inconsistent descriptors$/)
  if (descriptors) return t('artifact.run.reasonDescriptorMismatch', { metricId: descriptors[1] })
  return reason
}

type GoldEvidence = RunArtifactCaseV2['benchmark_case']['gold']['evidence'][number]

function EvidenceRoleGroup({ evidence, title, tone, sourceBusy, onOpen }: { evidence: GoldEvidence[]; title: string; tone: 'supporting' | 'warning'; sourceBusy: boolean; onOpen: (items: GoldEvidence[]) => void }) {
  const { t } = useLocale()
  const roleOrder: GoldEvidence['role'][] = ['required', 'supporting', 'conflicting', 'near_miss', 'negative_scope']
  return <section className={`case-evidence-role-group case-evidence-role-group--${tone}`}>
    <header><b>{title}</b><span>{evidence.length}</span></header>
    {roleOrder.map((role) => {
      const items = evidence.filter((item) => item.role === role)
      if (!items.length) return null
      return <section className={`case-evidence-role case-evidence-role--${role}`} key={role}>
        <h5>{t(`artifact.source.role.${role}` as MessageKey)}</h5>
        <div className="case-answer-evidence__items">{items.map((item, index) => <article key={item.evidence_id}><span>{String(index + 1).padStart(2, '0')}</span><p>{item.canonical_value}</p><Button variant="quiet" disabled={sourceBusy} onClick={() => onOpen([item])}><Eye size={13} />{t('artifact.source.locate')}</Button></article>)}</div>
      </section>
    })}
  </section>
}

function numberField(value: Record<string, unknown>, key: string): number | null {
  const field = value[key]
  return typeof field === 'number' && Number.isFinite(field) ? field : null
}

function stringField(value: Record<string, unknown>, key: string): string | null {
  const field = value[key]
  return typeof field === 'string' && field ? field : null
}

function PipelineSummary({ localizations, deltas, technical }: { localizations: Array<Record<string, unknown>>; deltas: Array<Record<string, unknown>>; technical: Record<string, unknown> }) {
  const { t, formatPercent } = useLocale()
  const stageLabel = (stage: string | null) => ({ ingestion: t('artifact.pipeline.stageIngestion'), candidate: t('artifact.pipeline.stageCandidate'), ranked: t('artifact.pipeline.stageRanked'), context: t('artifact.pipeline.stageContext') } as Record<string, string>)[stage ?? ''] ?? stage ?? t('common.unknown')
  const transitionLabel = (transition: string | null) => ({ candidate_to_ranked: t('artifact.pipeline.candidateToRanked'), ranked_to_context: t('artifact.pipeline.rankedToContext') } as Record<string, string>)[transition ?? ''] ?? transition ?? t('common.unknown')
  const range = (item: Record<string, unknown>, lowerKey: string, upperKey: string) => {
    const lower = numberField(item, lowerKey)
    const upper = numberField(item, upperKey)
    if (lower === null || upper === null) return t('common.unavailable')
    return Math.abs(lower - upper) < 1e-9 ? formatPercent(lower) : `${formatPercent(lower)}–${formatPercent(upper)}`
  }
  return <details className="run-localization-details" open>
    <summary>{t('artifact.pipeline.title')}</summary>
    <p>{t('artifact.pipeline.description')}</p>
    <div>{localizations.map((item, index) => {
      const stage = stringField(item, 'stage')
      const cutoff = numberField(item, 'cutoff')
      return <span key={`${stage}-${cutoff ?? 'all'}-${index}`}><b>{stageLabel(stage)}{cutoff === null ? '' : ` @${cutoff}`}</b><StatusBadge state={stringField(item, 'status') ?? 'unavailable'} /><small>{t('artifact.pipeline.coverage')}: {range(item, 'coverage_lower', 'coverage_upper')}</small><small>{t('artifact.pipeline.completeRecall')}: {range(item, 'complete_recall_lower', 'complete_recall_upper')}</small></span>
    })}</div>
    {!!deltas.length && <><h5>{t('artifact.pipeline.lossTitle')}</h5><div>{deltas.map((item, index) => {
      const transition = stringField(item, 'transition')
      const loss = numberField(item, 'loss_fraction')
      const gain = numberField(item, 'gain_fraction')
      return <span key={`${transition}-${index}`}><b>{transitionLabel(transition)}</b><StatusBadge state={stringField(item, 'status') ?? 'unavailable'} /><small>{t('artifact.pipeline.loss')}: {loss === null ? t('common.unavailable') : formatPercent(loss)}</small><small>{t('artifact.pipeline.gain')}: {gain === null ? t('common.unavailable') : formatPercent(gain)}</small></span>
    })}</div></>}
    <details className="pipeline-raw-records"><summary>{t('artifact.pipeline.rawRecords')}</summary><pre>{JSON.stringify({ localizations, pipeline_deltas: deltas, ...technical }, null, 2)}</pre></details>
  </details>
}

export function RunSystemVersions({ profiles }: {
  profiles: NonNullable<ArtifactOverviewV2['manifest']>['runtime_profiles']
}) {
  const { t } = useLocale()
  // Multiple runtime configurations can refer to one tested revision.
  const versions = new Map(profiles.map((profile) => [
    JSON.stringify([profile.system_id, profile.system_version]), profile,
  ]))
  return <section className="run-system-versions">
    <h3>{t('artifact.run.systemVersions')}</h3>
    {versions.size ? <dl>
      {Array.from(versions, ([key, profile]) => <div key={key}>
        <dt>{profile.system_id}</dt>
        <dd><code>{profile.system_version}</code></dd>
      </div>)}
    </dl> : <p>{t('artifact.run.systemVersionMissing')}</p>}
  </section>
}

export function ArtifactRunDetailPage({ runId, runs, go, onChanged, reviewRefresh = 0 }: { reviewRefresh?: number; runId: string; runs: RunRecordViewV2[]; go: Go; onChanged?: () => Promise<unknown> | void }) {
  const { t, formatDate } = useLocale()
  const [overview, setOverview] = useState<ArtifactOverviewV2 | null>(null)
  const [reviewSummary, setReviewSummary] = useState<RunReviewSummary | null>(null)
  const [reviewSummaryError, setReviewSummaryError] = useState('')
  const [loadError, setLoadError] = useState('')
  const [presentedName, setPresentedName] = useState('')
  const [nameDraft, setNameDraft] = useState('')
  const [nameBusy, setNameBusy] = useState(false)
  const summaryRequest = useRef(0)
  const run = runs.find((item) => item.run_id === runId)
  const runState = run?.state
  const artifactDigest = run?.artifact_digest

  useEffect(() => {
    if (!runId || !run) return
    const request = ++summaryRequest.current
    setOverview(null)
    setReviewSummary(null)
    setLoadError('')
    setReviewSummaryError('')
    void Promise.allSettled([api.summary(runId), api.runReviewSummary(runId)]).then(([overviewResult, reviewResult]) => {
      if (request !== summaryRequest.current) return
      if (overviewResult.status === 'fulfilled') setOverview(overviewResult.value)
      else setLoadError(overviewResult.reason instanceof Error ? overviewResult.reason.message : String(overviewResult.reason))
      if (reviewResult.status === 'fulfilled' && reviewResult.value.run_id === runId && reviewResult.value.schema_version === 'run-review-summary/3') {
        setReviewSummary(reviewResult.value)
      } else setReviewSummaryError('unavailable')
    })
    return () => { summaryRequest.current += 1 }
  }, [runId, runState, artifactDigest, reviewRefresh])

  useEffect(() => {
    const name = run ? displayRunTitle(run) : ''
    setPresentedName(name)
    setNameDraft(name)
  }, [runId, run?.display_name, run?.experiment_id])

  if (!run) return <><ResultPageIntro title={t('artifact.run.title')} description={t('artifact.run.description')} actions={<Button onClick={() => go('runs')}><ArrowLeft size={16} />{t('artifact.common.back')}</Button>} /><Empty>{t('artifact.run.notFound')}</Empty></>

  const summary = overview?.summary
  const required = new Set(summary?.leaderboard_eligibility.required_metric_ids ?? [])
  const coreMetrics = summary?.metrics.filter((metric) => required.has(metric.metric_id)) ?? []
  const diagnosticMetrics = summary?.metrics.filter((metric) => !required.has(metric.metric_id)) ?? []
  const eligibilityReasons = summary?.leaderboard_eligibility.reasons.map((reason) => localizedEligibilityReason(reason, t)) ?? []
  const allCoreZero = coreMetrics.length > 0 && coreMetrics.every((metric) => metric.status === 'observed' && metric.value === 0)
  const reviewSourceCounts = (cases: RunReviewSummary['correctness']['cases']) => cases.reduce<Record<string, number>>((counts, item) => ({ ...counts, [item.effective_source]: (counts[item.effective_source] ?? 0) + 1 }), {})
  const correctnessSources = reviewSummary ? reviewSourceCounts(reviewSummary.correctness.cases) : {}
  const supportSources = reviewSummary ? reviewSourceCounts(reviewSummary.answer_support.cases) : {}
  const saveName = async () => {
    if (!nameDraft.trim()) return
    setNameBusy(true)
    try {
      const result = await api.renameRun(run.run_id, { display_name: nameDraft.trim() })
      setPresentedName(displayRunTitle(result.run))
      setNameDraft(displayRunTitle(result.run))
      await onChanged?.()
      setLoadError('')
    } catch (cause) {
      setLoadError(cause instanceof Error ? cause.message : String(cause))
    } finally { setNameBusy(false) }
  }
  const metricCard = (metric: NonNullable<typeof summary>['metrics'][number]) => {
    const resolved = resolveMetricDescriptor(metric, overview?.metric_descriptors ?? [])
    return <ArtifactMetricCell key={metric.metric_id} metric={metric} descriptor={resolved.descriptor} descriptorConflict={resolved.conflict} />
  }

  return <>
    <ResultPageIntro title={t('artifact.run.title')} description={t('artifact.run.description')} actions={<Button onClick={() => go('runs')}><ArrowLeft size={16} />{t('artifact.common.back')}</Button>} />
    {loadError && <ErrorBanner message={loadError} />}
    <Surface className="run-detail-overview" tone="inspector">
      <header><div><span className="eyebrow">{run.adapter_id} · {formatDate(run.started_at ?? run.created_at)}</span><h2>{presentedName}</h2></div><div><StatusBadge state={run.state} />{overview?.verification && <span className={overview.verification.valid ? 'integrity integrity--ok' : 'integrity'}><ShieldCheck size={16} />{overview.verification.valid ? t('artifact.run.integrityOk') : t('artifact.run.integrityFailed')}</span>}</div></header>
      <details className="run-name-editor"><summary>{t('artifact.run.rename')}</summary><div><input value={nameDraft} maxLength={160} onChange={(event) => setNameDraft(event.target.value)} /><Button disabled={nameBusy || !nameDraft.trim()} onClick={() => void saveName()}>{nameBusy ? t('artifact.run.saving') : t('artifact.run.saveName')}</Button></div></details>
      {overview && <AvailabilityNotice value={overview} />}
      <div className="run-detail-facts"><span><small>{t('artifact.run.system')}</small><b>{run.system_id}</b></span><span><small>{t('artifact.run.benchmarkRelease')}</small><b>{overview?.manifest?.benchmark_identity.release_id ?? run.benchmark_release_id}</b></span><span><small>{t('artifact.run.created')}</small><b>{formatDate(run.created_at)}</b></span><span><small>{t('artifact.run.contract')}</small><b>{overview?.artifact_contract_version ?? '—'}</b></span></div>
      {overview?.run_id === run.run_id && overview.availability === 'available' &&
        <RunSystemVersions profiles={overview.manifest?.runtime_profiles ?? []} />}
      {summary && <section className="run-judgment-summary"><div><span>{t('artifact.run.leaderboard')}</span><b>{summary.leaderboard_eligibility.eligible ? t('artifact.run.eligible') : t('artifact.run.ineligible')}</b>{summary.leaderboard_eligibility.eligible ? <small>{t('artifact.run.eligibleReason')}</small> : <><small>{t('artifact.run.ineligibleReasonCount', { count: eligibilityReasons.length })}</small><details className="leaderboard-reasons"><summary>{t('artifact.run.showIneligibleReasons')}</summary><ul>{eligibilityReasons.map((reason) => <li key={reason}>{reason}</li>)}</ul></details></>}</div><div><span>{t('artifact.run.caseCount')}</span><b>{summary.case_count}</b><small>{Object.entries(summary.execution_status_counts).map(([status, count]) => `${enumLabel(status, t)} ${count}`).join(' · ')}</small></div><div><span>{t('artifact.run.coreMetrics')}</span><b>{coreMetrics.filter((metric) => metric.status === 'observed').length}/{coreMetrics.length}</b><small>{t('artifact.run.requiredMetrics')}</small></div></section>}
      {reviewSummary && <section className="run-effective-reviews"><header><div><h3>{t('artifact.review.effectiveSummary')}</h3><p>{t('artifact.review.effectiveSummaryHint')}</p></div><StatusBadge state={reviewSummary.raw_artifact_metrics_immutable ? 'immutable' : 'warning'} /></header><div><article><b>{t('artifact.review.correctnessTitle')}</b><p>{Object.entries(reviewSummary.correctness.counts).map(([verdict, count]) => `${enumLabel(verdict, t)} ${count}`).join(' · ')}</p><small>{t('artifact.review.effectiveSources', { sources: Object.entries(correctnessSources).map(([source, count]) => `${enumLabel(source, t)} ${count}`).join(' · ') })}</small></article><article><b>{t('artifact.review.supportTitle')}</b><p>{Object.entries(reviewSummary.answer_support.counts).map(([verdict, count]) => `${enumLabel(verdict, t)} ${count}`).join(' · ')}</p><small>{t('artifact.review.effectiveSources', { sources: Object.entries(supportSources).map(([source, count]) => `${enumLabel(source, t)} ${count}`).join(' · ') })}</small><SupportCoverage coverage={reviewSummary.answer_support.coverage} /></article></div></section>}
      {reviewSummaryError && <p className="artifact-unavailable-note">{t('artifact.review.summaryUnavailable')}</p>}
      {!!coreMetrics.length && <section className="run-core-metrics"><h3>{t('artifact.run.formalMetrics')}</h3>{allCoreZero && <p className="artifact-unavailable-note">{t('artifact.run.zeroMetrics')}</p>}<div className="metric-grid">{coreMetrics.map(metricCard)}</div></section>}
      <Button variant="primary" onClick={() => go('cases', { run: run.run_id })}>{t('artifact.run.viewCases')} <ArrowRight size={16} /></Button>
      <details className="run-technical-details"><summary>{t('artifact.run.technicalDetails')}</summary><div className="run-technical-details__body"><section className="run-technical-identifiers"><span><small>{t('artifact.run.runId')}</small><code>{run.run_id}</code></span><span><small>{t('artifact.run.digest')}</small><code>{overview?.manifest?.artifact_digest ?? '—'}</code></span><span><small>{t('artifact.run.runtimeProfiles')}</small><b>{overview?.manifest?.runtime_profiles.length ?? 0}</b></span><span><small>{t('artifact.run.observationProfiles')}</small><b>{overview?.manifest?.observation_profiles.length ?? 0}</b></span></section>{!!diagnosticMetrics.length && <section className="metric-breakdown"><h4>{t('artifact.run.diagnosticMetrics')}</h4><div className="metric-grid">{diagnosticMetrics.map(metricCard)}</div></section>}</div></details>
    </Surface>
  </>
}

export function ArtifactCasesPage({ runs, initialRun, go, replace = go, reviewRefresh = 0 }: {
  runs: RunRecordViewV2[]; initialRun: string; go: Go; replace?: Go; reviewRefresh?: number
}) {
  const { t } = useLocale()
  const runId = resolveCasesRunId(runs, initialRun)
  const run = runs.find(item => item.run_id === runId)
  useEffect(() => {
    if (initialRun && runId && initialRun !== runId) replace('cases', { run: runId })
  }, [initialRun, replace, runId])

  return <>
    <ResultPageIntro title={t('artifact.cases.title')} description={t('artifact.cases.description')} actions={run ? <Button onClick={() => go('run-detail', { run: run.run_id })}><ArrowLeft size={16} />{t('artifact.cases.back')}</Button> : undefined} />
    {run
      ? <RunCases key={JSON.stringify([runId, run.state, run.artifact_digest])} run={run} refresh={reviewRefresh} />
      : <Empty>{t('artifact.cases.noRuns')}</Empty>}
  </>
}

const caseKey = (item: Pick<RunCaseIndexEntryV2, 'case_id' | 'repetition'>) => `${item.repetition}:${item.case_id}`

function RunCases({ run, refresh }: { run: RunRecordViewV2; refresh: number }) {
  const { t } = useLocale()
  const runId = run.run_id
  const [index, setIndex] = useState<ArtifactCaseIndexViewV2 | null>(null)
  const [selected, setSelected] = useState('')
  const [detail, setDetail] = useState<ArtifactCaseViewV2 | null>(null)
  const [error, setError] = useState('')
  const selectedCase = index?.cases.find(item => caseKey(item) === selected)
  const current = detail?.availability === 'available' && detail.artifact_case && caseKey(detail.artifact_case) === selected
    ? detail.artifact_case : null
  const reviews = useCaseReviews(runId, current, refresh)
  const outcomes = useMemo(() => new Map(reviews.summary?.correctness.cases.map(item => [caseKey(item), item])), [reviews.summary])
  const verdictFor = (item: RunCaseIndexEntryV2) => {
    const result = outcomes.get(caseKey(item))
    // Apply a newer selected decision immediately while a full scan is pending.
    if (caseKey(item) === selected && reviews.overlay) {
      const latest = reviews.overlay.answer_correctness
      if (!result || (latest.review_revision ?? 0) >= (result.review_revision ?? 0)) {
        return latest.effective_verdict
      }
    }
    return result?.effective_verdict
  }

  useEffect(() => {
    let active = true
    void api.caseIndex(runId).then(value => {
      if (!active || value.run_id !== runId) return
      setIndex(value)
      setSelected(value.cases[0] ? caseKey(value.cases[0]) : '')
    }).catch(cause => { if (active) setError(cause instanceof Error ? cause.message : String(cause)) })
    return () => { active = false }
  }, [runId])

  useEffect(() => {
    if (!selectedCase) return
    let active = true
    setDetail(null)
    setError('')
    void api.case(runId, selectedCase.case_id, selectedCase.repetition).then(value => {
      if (active && value.run_id === runId) setDetail(value)
    }).catch(cause => { if (active) setError(cause instanceof Error ? cause.message : String(cause)) })
    return () => { active = false }
  }, [runId, selectedCase])

  return <>
    {error && <ErrorBanner message={error} />}
    {reviews.summaryFailed && <p className="artifact-unavailable-note">{t('artifact.review.summaryUnavailable')}</p>}
    {!index ? <p>{t('artifact.cases.loading')}</p> : !index.cases.length ? <Empty>{t('artifact.cases.empty')}</Empty> :
      <div className="case-layout">
        <aside className="case-index">{index.cases.map(item => <CaseIndexButton key={caseKey(item)} item={item}
          judgment={verdictFor(item)} active={selected === caseKey(item)} onClick={() => setSelected(caseKey(item))} />)}</aside>
        <div className="case-detail">
          {reviews.overlayFailed && <p className="artifact-unavailable-note">{t('artifact.review.overlayUnavailable')}</p>}
          {current
            ? <PersistedCaseDetail key={selected} value={current} run={run} reviewOverlay={reviews.overlay} reviewSummary={reviews.summary} onReviewed={reviews.reload} />
            : detail && detail.availability !== 'available' ? <AvailabilityNotice value={detail} />
              : <p>{t('artifact.cases.loadingCase')}</p>}
        </div>
      </div>}
  </>
}

function CaseIndexButton({ item, judgment: effectiveJudgment, active, onClick }: { item: RunCaseIndexEntryV2; judgment?: string; active: boolean; onClick: () => void }) {
  const judgment = effectiveJudgment ?? item.answer_judgment.value ?? item.answer_judgment.status
  return <button className={active ? 'active' : ''} onClick={onClick}><span>R{item.repetition}</span><b>{item.question}</b>{item.status === 'completed' ? <StateMark state={judgment} /> : <StateMark state={item.status} />}</button>
}

function PersistedCaseDetail({ value, run, reviewOverlay, reviewSummary, onReviewed }: {
  value: RunArtifactCaseV2; run: RunRecordViewV2; reviewOverlay: CaseReviewOverlay | null; reviewSummary: RunReviewSummary | null; onReviewed: () => void
}) {
  const { t } = useLocale()
  const answer = value.benchmark_case.gold.answer.canonical
  const gold = value.benchmark_case.gold
  const trace = value.adapter_result?.trace
  const reviewable = reviewOverlay?.answer_correctness.reviewable === true
  const supportReviewable = reviewOverlay?.answer_support.reviewable === true
  const unavailable = reviewOverlay?.answer_correctness.reviewable === false
  const supportUnavailable = reviewOverlay?.answer_support.reviewable === false
  const supportReason = reviewOverlay?.answer_support.unavailable_reason
  const supportMessage = t(supportReason ? reasonLabels[supportReason] : 'artifact.review.overlayUnavailable')
  const [sourceDocument, setSourceDocument] = useState<FormalDocumentView | null>(null)
  const [sourceIds, setSourceIds] = useState<string[]>([])
  const [sourceTitle, setSourceTitle] = useState('')
  const [sourceHighlightGroups, setSourceHighlightGroups] = useState<Array<{ id: string; label: string; tone: 'required' | 'context' | 'near-miss' | 'negative'; objectIds: string[] }>>([])
  const [sourceOpen, setSourceOpen] = useState(false)
  const [sourceBusy, setSourceBusy] = useState(false)
  const [sourceError, setSourceError] = useState('')

  const roleTone = (role: GoldEvidence['role']): 'required' | 'context' | 'near-miss' | 'negative' => role === 'supporting' ? 'context' : role === 'conflicting' || role === 'near_miss' ? 'near-miss' : role === 'negative_scope' ? 'negative' : 'required'
  const goldHighlightGroups = (items: GoldEvidence[]) => items.map((item) => ({ id: item.evidence_id, label: t(`artifact.source.role.${item.role}` as MessageKey), tone: roleTone(item.role), objectIds: [item.canonical_object_id] }))
  const openSource = async (objectIds: string[], title: string, highlightGroups: typeof sourceHighlightGroups = []) => {
    if (!objectIds.length) { setSourceError(t('artifact.source.unmapped')); return }
    if (!run?.benchmark_release_id) { setSourceError(t('artifact.source.releaseUnavailable')); return }
    setSourceBusy(true); setSourceError('')
    try {
      const document = sourceDocument ?? await api.formalDatasetDocument(run.benchmark_release_id)
      setSourceDocument(document); setSourceIds([...new Set(objectIds)]); setSourceHighlightGroups(highlightGroups); setSourceTitle(title); setSourceOpen(true)
    } catch (cause) { setSourceError(cause instanceof Error ? cause.message : String(cause)) } finally { setSourceBusy(false) }
  }

  const correctnessHistory = reviewOverlay?.answer_correctness.review.history ?? []
  const llmDecision = reviewable ? latestBySource(correctnessHistory, 'llm') : null
  const humanDecision = reviewable ? latestBySource(correctnessHistory, 'human') : null
  const supportReview = reviewOverlay?.answer_support.review
  const supportDecision = supportReviewable
    ? supportReview?.history.find((item) => item.revision === reviewOverlay?.answer_support.review_revision) ?? null
    : null
  const correctnessBatch = reviewOverlay?.answer_correctness.batch_status
  const supportBatch = reviewOverlay?.answer_support.batch_status
  const supportingGoldEvidence = gold.evidence.filter((item) => item.role === 'required' || item.role === 'supporting')
  const nonSupportingGoldEvidence = gold.evidence.filter((item) => item.role !== 'required' && item.role !== 'supporting')
  const goldSourceIds = supportingGoldEvidence.map((item) => item.canonical_object_id)
  const generatedAnswer = trace?.answer.content === ''
    ? t('page.cases.emptyAnswer')
    : trace?.answer.content ?? t('common.unavailable')
  const generatedAnswerPreviewLimit = 480
  const generatedAnswerIsLong = generatedAnswer.length > generatedAnswerPreviewLimit
  const generatedAnswerPreview = generatedAnswerIsLong
    ? `${generatedAnswer.slice(0, generatedAnswerPreviewLimit).trimEnd()}…`
    : generatedAnswer

  return <>
    <section className="question-block"><span>{t('artifact.case.repetitionSeed', { repetition: value.repetition, seed: value.seed })}</span><h2>{value.benchmark_case.question}</h2></section>
    {value.error && <ErrorBanner message={`${value.error.code}: ${value.error.message}`} />}
    <section className="case-judgments" aria-label={t('artifact.review.threeLayers')}><Surface className="case-judgment-card case-judgment-card--answer"><span>{t('artifact.review.rule')}</span><StateMark state={value.answer_judgment.value ?? value.answer_judgment.status} /><p>{localizedRuleReason(value.answer_judgment.reason, t)}</p></Surface><Surface className="case-judgment-card"><span>{t('artifact.review.llm')}</span><StateMark state={unavailable ? 'unavailable' : llmDecision?.verdict ?? correctnessBatch?.state ?? 'not_started'} /><p>{unavailable ? t('artifact.review.noAnswer') : llmDecision ? `${enumLabel(llmDecision.verdict, t)} · ${llmDecision.note || t('artifact.review.noNote')}` : correctnessBatch?.detail || t('artifact.review.llmPending')}</p></Surface><Surface className="case-judgment-card"><span>{t('artifact.review.human')}</span><StateMark state={unavailable ? 'unavailable' : humanDecision?.verdict ?? 'not_started'} /><p>{unavailable ? t('artifact.review.noAnswer') : humanDecision ? `${enumLabel(humanDecision.verdict, t)} · ${humanDecision.note || t('artifact.review.noNote')}` : t('artifact.review.humanPending')}</p></Surface></section>
    <section className="case-judgments case-judgments--diagnostics"><Surface className="case-judgment-card case-judgment-card--evidence"><span>{t('artifact.case.evidenceCoverage')}</span><StateMark state={value.evidence_judgment.value ?? value.evidence_judgment.status} /><p>{localizedProofReason(value.evidence_judgment.reason, t) || t('artifact.case.evidenceCoverageNote')}</p></Surface><Surface className="case-judgment-card case-judgment-card--support"><span>{t('artifact.review.support')}</span><StateMark state={supportUnavailable ? 'unavailable' : supportDecision?.verdict ?? supportBatch?.state ?? 'not_started'} /><p>{supportUnavailable ? supportMessage : supportDecision ? `${enumLabel(supportDecision.verdict, t)} · ${supportDecision.note || t('artifact.review.noNote')}` : supportBatch?.detail || t('artifact.review.supportPending')}</p></Surface><Surface className="case-judgment-card"><span>{t('artifact.case.failureAttribution')}</span><StateMark state={value.evaluation.failure?.kind ?? 'complete'} /><p>{localizedFailureReason(value.evaluation.failure?.kind, value.evaluation.failure?.reason, t)}</p></Surface></section>
    <div className="answer-pair"><Surface tone="inset"><span>{t('page.cases.goldAnswer')}</span><p>{Array.isArray(answer) ? answer.join(' · ') : answer ?? '—'} {gold.answer.unit ?? ''}</p></Surface><Surface><span>{t('page.cases.generatedAnswer')}</span><p>{generatedAnswerPreview}</p>{generatedAnswerIsLong && <details className="generated-answer-full"><summary>{t('artifact.case.showFullAnswer', { count: generatedAnswer.length })}</summary><p>{generatedAnswer}</p></details>}<small>{trace ? `${enumLabel(trace.answer.observation_status, t)} · ${enumLabel(trace.answer.completeness, t)}` : enumLabel(value.trace_validation.status, t)}</small></Surface></div>
    {value.evaluation.failure && <details className="case-diagnostics" open><summary>{t('artifact.case.zeroDiagnosis')}</summary><p>{localizedFailureReason(value.evaluation.failure.kind, value.evaluation.failure.reason, t)}</p><small>{t('artifact.case.exactEvidenceNote')}</small>{value.evaluation.failure.proof_subjects.map((subject) => <small key={subject}><code>{subject}</code></small>)}</details>}
    <details className="case-audit-details" open><summary>{t('artifact.case.auditDetails')}</summary><div className="case-audit-details__body">
      <Surface className="case-answer-evidence">
        <header><div><span className="eyebrow">{t('artifact.source.goldEvidence')}</span><h4>{gold.gold_revision_id}</h4><p>{t('artifact.source.goldDescription')}</p></div><Button variant="primary" disabled={sourceBusy || !goldSourceIds.length} onClick={() => void openSource(goldSourceIds, t('artifact.source.goldEvidence'), goldHighlightGroups(supportingGoldEvidence))}><Eye size={15} />{sourceBusy ? t('artifact.source.opening') : t('artifact.source.open')}</Button></header>
        {sourceError && <ErrorBanner message={sourceError} />}
        <EvidenceRoleGroup evidence={supportingGoldEvidence} title={t('artifact.source.supportingEvidence')} tone="supporting" sourceBusy={sourceBusy} onOpen={(items) => void openSource(items.map((item) => item.canonical_object_id), t('artifact.source.supportingEvidence'), goldHighlightGroups(items))} />
        {nonSupportingGoldEvidence.length > 0 && <EvidenceRoleGroup evidence={nonSupportingGoldEvidence} title={t('artifact.source.nonSupportingEvidence')} tone="warning" sourceBusy={sourceBusy} onOpen={(items) => void openSource(items.map((item) => item.canonical_object_id), t('artifact.source.nonSupportingEvidence'), goldHighlightGroups(items))} />}
      </Surface>
      <ReviewPanels overlay={reviewOverlay} summary={reviewSummary} onReviewed={onReviewed} />
      {!trace && <p className="artifact-unavailable-note">{value.trace_validation.reason ?? t('artifact.case.traceUnavailable')}</p>}
      {trace && <><Surface tone="inset"><span className="eyebrow">{t('artifact.case.ingestionCatalog')}</span><p>{enumLabel(trace.ingestion_catalog.observation_status, t)} · {enumLabel(trace.ingestion_catalog.completeness, t)} · {t('artifact.case.runtimeItems', { count: trace.presentation_proof_counts?.ingestion_catalog_items ?? trace.ingestion_catalog.items.length })}</p>{trace.ingestion_catalog.reason && <small>{trace.ingestion_catalog.reason}</small>}</Surface><StageObservationPanel title={t('artifact.pipeline.stageCandidate')} observation={trace.raw_retrieval} onOpenSource={(ids) => void openSource(ids, t('artifact.pipeline.stageCandidate'))} /><StageObservationPanel title={t('artifact.pipeline.stageRanked')} observation={trace.ranked_retrieval} onOpenSource={(ids) => void openSource(ids, t('artifact.pipeline.stageRanked'))} /><StageObservationPanel title={t('artifact.pipeline.stageContext')} observation={trace.final_context} onOpenSource={(ids) => void openSource(ids, t('artifact.pipeline.stageContext'))} /><Surface tone="inset"><span className="eyebrow">{t('artifact.case.transformations')}</span><p>{t('artifact.case.transformationSummary', { transformations: trace.presentation_proof_counts?.transformations ?? trace.transformations.length, mappings: trace.presentation_proof_counts?.mapping_diagnostics ?? trace.mapping_diagnostics.length })}</p><small>{t('artifact.case.traceDigest', { digest: trace.trace_digest })}</small></Surface></>}
      <section className="metric-breakdown"><h4>{t('artifact.case.persistedMetrics')}</h4><p className="semantic-note">{t('artifact.case.metricMeaning')}</p><div className="metric-grid">{value.evaluation.metrics.map((metric) => <ArtifactMetricCell key={metric.metric_id} metric={metric} descriptor={metric.descriptor} />)}</div></section>
      <PipelineSummary localizations={value.evaluation.localizations} deltas={value.evaluation.pipeline_deltas} technical={{ runtime_profile: trace?.runtime_profile, observation_profile: trace?.observation_profile, run_id: run?.run_id }} />
    </div></details>
    {sourceOpen && sourceDocument && run?.benchmark_release_id && <Modal className="case-evidence-modal" title={sourceTitle} eyebrow={t('artifact.source.location')} closeLabel={t('artifact.source.close')} onClose={() => setSourceOpen(false)}><FormalDocumentViewer view={sourceDocument} evidenceIds={sourceIds} highlightGroups={sourceHighlightGroups} onBack={() => setSourceOpen(false)} sourceUrl={api.formalDatasetSourceUrl(run.benchmark_release_id)} nativeUrl={api.formalDatasetNativeDocumentUrl(run.benchmark_release_id)} /></Modal>}
  </>
}

export function ArtifactComparePage({ runs }: { runs: RunRecordViewV2[] }) {
  const { t, formatPercent } = useLocale()
  const [selected, setSelected] = useState<string[]>([])
  const [tier, setTier] = useState('task_comparable')
  const [result, setResult] = useState<ComparisonResponse | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const compareRequest = useRef(0)
  const invalidateComparison = () => { compareRequest.current += 1; setResult(null); setError(''); setBusy(false) }
  const compare = async () => {
    const request = ++compareRequest.current
    setBusy(true); setResult(null); setError('')
    try {
      const next = await api.compare(selected, tier)
      if (request === compareRequest.current) setResult(next)
    } catch (cause) {
      if (request === compareRequest.current) setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      if (request === compareRequest.current) setBusy(false)
    }
  }
  const metricIds = useMemo(() => Array.from(new Set(result?.runs.flatMap((entry) => entry.summary.summary?.metrics.map((metric) => metric.metric_id) ?? []) ?? [])).sort(), [result])
  return <><ResultPageIntro title={t('page.compare.title')} description={t('artifact.compare.description')} /><Surface className="compare-controls"><label>{t('page.compare.tier')}<select value={tier} onChange={(event) => { setTier(event.target.value); invalidateComparison() }}><option value="task_comparable">{t('page.compare.taskComparable')}</option><option value="strict_controlled">{t('page.compare.strictControlled')}</option><option value="exploratory">{t('page.compare.exploratory')}</option></select></label><Button variant="primary" disabled={busy || selected.length < 2} onClick={() => void compare()}><GitCompareArrows size={16} />{busy ? t('page.compare.validating') : t('page.compare.validate')}</Button></Surface><div className="run-picker">{runs.map((run) => <label key={run.run_id}><input type="checkbox" checked={selected.includes(run.run_id)} onChange={(event) => { setSelected(event.target.checked ? [...selected, run.run_id] : selected.filter((id) => id !== run.run_id)); invalidateComparison() }} /><span><b>{displayRunTitle(run)}</b><small>{run.adapter_id} · {run.run_id.slice(0, 8)}</small></span></label>)}</div>{error && <ErrorBanner message={error} />}{result && <section className="comparison-result"><header className={result.compatible ? 'comparison-contract comparison-contract--ok' : 'comparison-contract'}><div>{result.compatible ? <CheckCircle2 /> : <Archive />}<span><b>{result.compatible ? t('page.compare.satisfied') : t('page.compare.rejected')}</b><small>{enumLabel(result.tier, t)}</small></span></div><strong>{result.may_declare_winner ? t('page.compare.winnerEligibleShort') : t('page.compare.noWinner')}</strong></header>{!!result.reasons.length && <ul className="reason-list">{result.reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul>}<div className="comparison-table"><div className="comparison-row comparison-row--head"><span>{t('page.compare.metricContract')}</span>{result.runs.map((entry) => <span key={entry.run.run_id}>{displayRunTitle(entry.run)}</span>)}</div>{metricIds.map((id) => { const decision = result.metric_decisions.find((item) => item.metric_id === id); return <div className="comparison-row" key={id}><span className="comparison-metric-label"><b>{id}</b><StateMark state={decision?.comparable ? 'comparable' : 'not_comparable'} />{decision && Object.entries(decision.coverage_by_run).map(([runId, coverage]) => <small key={runId}>{runId.slice(0, 8)} · {t('artifact.compare.observedCoverage', { value: formatPercent(coverage) })}</small>)}{!!decision?.reasons.length && <small>{decision.reasons.join(' · ')}</small>}</span>{result.runs.map((entry) => { const metric = entry.summary.summary?.metrics.find((item) => item.metric_id === id); if (!metric) return <span key={entry.run.run_id}><StateMark state="unavailable" /></span>; const resolved = resolveMetricDescriptor(metric, entry.summary.metric_descriptors); return <span key={entry.run.run_id}><ArtifactMetricCell metric={metric} descriptor={resolved.descriptor} descriptorConflict={resolved.conflict} /></span> })}</div>})}</div><small>{t('page.compare.metricContract')}</small></section>}</>
}
