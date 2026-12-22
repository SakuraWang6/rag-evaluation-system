import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from 'react'
import { Archive, ArrowLeft, BrainCircuit, CheckCircle2, ChevronLeft, ChevronRight, CircleAlert, Database, Download, Eye, FileText, Gauge, ListTree, Play, Plus, RefreshCw, Search, ServerCog, ShieldCheck, Sparkles, Trash2, Upload, WandSparkles } from 'lucide-react'
import { api, ApiRequestError } from '../api'
import { authoringJobProgressLabel, isAuthoringJobActive, type AuthoringBackgroundJob, type AuthoringJobKind, type AuthoringJobLists, type AuthoringJobSnapshots } from '../authoringBackground'
import { canSubmitAuthoringReview, defaultAuthoringReleaseName, generationJobProgress, visibleDiscoveryJob, visibleGenerationJob } from '../authoringGeneration'
import { authoringAdmissionReasonMessageKey, authoringTargetRationaleMessageKey, buildHumanVerifiedDecision, canonicalAnswerEditorText, defaultSystemProfileKey, evaluationModelChoices, generationEligibleTargets, isEvaluationDraftRestorable, matchingAuthoringTargets, productSystemCheckMessageKey, productSystemCredentialEnvironmentKeys, productSystemCredentialPurpose, productSystemUnavailabilityMessageKey, qualityJobProgress, requiredQualityDimensions, resolutionForAnswerKind, resolutionWithEditedCanonical, selectedTargetInWindow, visibleTargetWindow, type AlternativeReviewDraft, type EvaluationModelChoice, type ProductSystemCheckId, type ProductSystemCheckStatus } from '../productFlow'
import type { AuthoringAnalysisJob, AuthoringCandidate, AuthoringDataset, AuthoringDiscoveryJob, AuthoringGenerationJob, AuthoringQualityJob, AuthoringResolution, AuthoringTarget, AuthoringTargetPreview, AuthoringTargetReassessment, CandidateQualityAssessment, EvaluationDraft, EvaluationDraftRequest, ExperimentSpec, FormalCaseContent, FormalCaseListItem, FormalDatasetsResponse, FormalDocumentView, FormalReleaseCaseIndexResponse, LLMConfigRevision, LLMProviderConfig, LLMProviderKind, LLMStage, LLMStageBinding, ProductSystemDraftTestResult, ProductSystemSummary, QualityDimension, SystemConnectionPayload, SystemProfile } from '../types'
import { useLocale } from '../i18n/context'
import { setNavigationGuard } from '../navigationGuard'
import type { MessageKey } from '../i18n'
import { ErrorBanner } from '../components'
import { Button, DisclosureSection, Modal, SegmentedControl, StatusBadge, Surface } from './primitives'
import { PageHeader } from './AppShell'

const TARGET_WINDOW_SIZE = 80

// Let React paint the reader shell before waiting on a potentially large
// source-faithful document projection.  The request itself is already in
// flight, so this costs no document-load time while keeping the click alive.
function yieldToBrowserPaint(): Promise<void> {
  return new Promise((resolve) => {
    if (typeof window === 'undefined') { resolve(); return }
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => resolve())
      return
    }
    window.setTimeout(resolve, 0)
  })
}

export async function downloadDocumentSource(sourceUrl: string, filename: string): Promise<void> {
  const response = await fetch(sourceUrl)
  if (!response.ok) throw new Error(`download failed (${response.status})`)
  const objectUrl = URL.createObjectURL(await response.blob())
  try {
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = filename
    link.style.display = 'none'
    document.body.append(link)
    link.click()
    link.remove()
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0)
  }
}

export async function loadNativeDocumentHtml(nativeUrl: string): Promise<string> {
  const response = await fetch(nativeUrl)
  if (!response.ok) throw new Error(`native document failed (${response.status})`)
  return response.text()
}

export function OverviewPage({ formalDatasets, systems, runs, onNewEvaluation, onAddDataset, onAddSystem }: { formalDatasets: FormalDatasetsResponse; systems: ProductSystemSummary[]; runs: number; onNewEvaluation: () => void; onAddDataset: () => void; onAddSystem: () => void }) {
  const { t } = useLocale()
  // Only an immutable, runnable Benchmark Release can start a native evaluation.
  const datasetCount = formalDatasets.releases.length
  const datasetReady = formalDatasets.releases.some((release) => release.runnable)
  const systemReady = systems.length > 0
  const runtimeReady = systems.some((system) => system.readiness_current === true)
  const ready = datasetReady && systemReady && runtimeReady
  const nextAction = !datasetReady ? onAddDataset : !systemReady || !runtimeReady ? onAddSystem : onNewEvaluation
  const nextLabel = !datasetReady ? t('page.overview.uploadDataset') : !systemReady || !runtimeReady ? t('page.overview.addSystem') : t('page.overview.newEvaluation')
  return <>
    <PageHeader title={t('page.overview.title')} actions={<Button variant="primary" onClick={nextAction}><Sparkles size={16} /> {nextLabel}</Button>} />
    <div className="onboarding-grid">
      <Surface className="onboarding-card" tone="inset"><Database size={18} /><b>{t('page.overview.datasets')}</b><strong>{datasetCount}</strong></Surface>
      <Surface className="onboarding-card" tone="inset"><ServerCog size={18} /><b>{t('page.overview.systems')}</b><strong>{systems.length}</strong></Surface>
      <Surface className="onboarding-card" tone="inset"><Archive size={18} /><b>{t('page.overview.runs')}</b><strong>{runs}</strong></Surface>
    </div>
    <Surface className={ready ? 'onboarding-next onboarding-next--ready' : 'onboarding-next'}>
      {ready ? <CheckCircle2 size={20} /> : <CircleAlert size={20} />}<div><b>{ready ? t('page.overview.readyTitle') : t('page.overview.setupTitle')}</b></div><Button onClick={nextAction}>{nextLabel} <ChevronRight size={16} /></Button>
    </Surface>
    <Surface className="setup-checklist" tone="inset">
      <span className={datasetReady ? 'ready' : ''}>{datasetReady ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.datasetReady')}</b><small>{datasetReady ? t('page.overview.complete') : t('page.overview.required')}</small></span>
      <span className={systemReady ? 'ready' : ''}>{systemReady ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.systemReady')}</b><small>{systemReady ? t('page.overview.complete') : t('page.overview.required')}</small></span>
      <span className={runtimeReady ? 'ready' : ''}>{runtimeReady ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.runtimeReady')}</b><small>{runtimeReady ? t('page.overview.complete') : t('page.overview.testRequired')}</small></span>
      <span className={ready ? 'ready' : ''}>{ready ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.runReady')}</b><small>{ready ? t('page.overview.complete') : t('page.overview.required')}</small></span>
    </Surface>
    <div className="onboarding-actions"><Button onClick={onAddDataset}>{t('page.overview.uploadDataset')}</Button><Button onClick={onAddSystem}>{t('page.overview.addSystem')}</Button><Button variant="primary" onClick={onNewEvaluation} disabled={!ready}>{t('page.overview.newEvaluation')}</Button></div>
  </>
}

type FormalReleaseSummary = FormalDatasetsResponse['releases'][number]
type FormalEvidence = FormalCaseContent['gold']['evidence'][number]
type AuthoringWorkspaceSnapshot = {
  targets: AuthoringTarget[]
  candidates: AuthoringCandidate[]
}

// Closing a modal unmounts its contents. Keep the already fetched review
// workspace in this page-session cache so reopening a DOCX authoring modal
// does not briefly look like an empty, new dataset while its API requests
// complete. The server remains the source of truth and refreshes it below.
const authoringWorkspaceSnapshots = new Map<string, AuthoringWorkspaceSnapshot>()

// Formal validation keeps reviewer approval separate from the actor that
// freezes a release.  The direct local flow has no release-manager field, so
// use a stable local release-manager identity rather than reusing the
// reviewer value and turning every approved Case/Gold into a self-approval
// after it is frozen.
const localReleaseManager = 'local-release-manager'

export function distinctAcceptedAnswers(answer: Pick<FormalCaseContent['gold']['answer'], 'canonical' | 'accepted_values'>): string[] {
  const canonicalValues = Array.isArray(answer.canonical)
    ? answer.canonical
    : answer.canonical === null
      ? []
      : [answer.canonical]
  const normalize = (value: string) => value.normalize('NFKC').trim().replace(/\s+/g, ' ').toLocaleLowerCase()
  const excluded = new Set(canonicalValues.map(normalize))
  const seen = new Set<string>()
  return answer.accepted_values.filter((value) => {
    const key = normalize(value)
    if (!key || excluded.has(key) || seen.has(key)) return false
    seen.add(key)
    return true
  })
}

export function ProductDatasetsPage({ formalDatasets, refresh, authoringDatasets, authoringJobs, authoringReconciling, authoringCatalogError, refreshAuthoring, observeAuthoringJobs, setForegroundAuthoringDataset }: {
  formalDatasets: FormalDatasetsResponse
  refresh: () => Promise<void>
  authoringDatasets: AuthoringDataset[]
  authoringJobs: AuthoringJobSnapshots
  authoringReconciling: string[]
  authoringCatalogError: string
  refreshAuthoring: (rediscoverJobs?: boolean) => Promise<AuthoringDataset[]>
  observeAuthoringJobs: (datasetId: string, jobs: AuthoringJobLists) => void
  setForegroundAuthoringDataset: (datasetId: string | null) => void
}) {
  const { t } = useLocale()
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [creationOpen, setCreationOpen] = useState(false)
  const [resumedAuthoringDataset, setResumedAuthoringDataset] = useState<AuthoringDataset | null>(null)
  const [authoringDirty, setAuthoringDirty] = useState(false)
  const [authoringJobActive, setAuthoringJobActive] = useState(false)
  const [workspaceBusyId, setWorkspaceBusyId] = useState('')
  const [deletingReleaseId, setDeletingReleaseId] = useState('')
  const [selectedRelease, setSelectedRelease] = useState<FormalReleaseSummary | null>(null)
  const [formalCaseIndex, setFormalCaseIndex] = useState<FormalReleaseCaseIndexResponse | null>(null)
  const [formalCaseIndexCache, setFormalCaseIndexCache] = useState<Record<string, FormalReleaseCaseIndexResponse>>({})
  const [formalCaseCache, setFormalCaseCache] = useState<Record<string, FormalCaseContent>>({})
  const [selectedFormalCase, setSelectedFormalCase] = useState<FormalCaseContent | null>(null)
  const [indexLoading, setIndexLoading] = useState(false)
  const [caseLoading, setCaseLoading] = useState(false)
  const [formalError, setFormalError] = useState('')
  const [formalCaseError, setFormalCaseError] = useState('')
  const formalCaseIndexRequests = useRef<Record<string, Promise<FormalReleaseCaseIndexResponse>>>({})
  const formalCaseRequests = useRef<Record<string, Promise<FormalCaseContent>>>({})
  const formalReleaseRequestToken = useRef(0)
  const formalCaseRequestToken = useRef(0)
  const [documentView, setDocumentView] = useState<FormalDocumentView | null>(null)
  const [formalDocumentCache, setFormalDocumentCache] = useState<Record<string, FormalDocumentView>>({})
  const formalDocumentRequests = useRef<Record<string, Promise<FormalDocumentView>>>({})
  const formalDocumentRequestToken = useRef(0)
  const [documentEvidenceIds, setDocumentEvidenceIds] = useState<string[]>([])
  const [documentHighlightGroups, setDocumentHighlightGroups] = useState<EvidenceHighlightGroup[]>([])
  const [documentCase, setDocumentCase] = useState<FormalCaseContent | null>(null)
  const [documentLoading, setDocumentLoading] = useState(false)
  const [documentError, setDocumentError] = useState('')
  useEffect(() => {
    if (!message) return
    const timer = window.setTimeout(() => setMessage(''), 3600)
    return () => window.clearTimeout(timer)
  }, [message])
  const refreshAll = async () => {
    await Promise.all([refresh(), refreshAuthoring()])
  }
  const handleAuthoringChanged = useCallback(async () => {
    await refreshAuthoring()
  }, [refreshAuthoring])
  const closeCreation = (force = false) => {
    if (!force && authoringJobActive && !window.confirm(t('product.datasets.activeJobCloseConfirm'))) return
    if (!force && authoringDirty && !window.confirm(t('product.datasets.closeDirtyConfirm'))) return
    setCreationOpen(false)
    setResumedAuthoringDataset(null)
    setAuthoringDirty(false)
    setAuthoringJobActive(false)
  }
  useEffect(() => {
    setNavigationGuard(creationOpen && authoringDirty ? t('product.datasets.closeDirtyConfirm') : null)
    return () => setNavigationGuard(null)
  }, [authoringDirty, creationOpen, t])
  const openCreation = async (workspace: AuthoringDataset | null = null) => {
    if (!workspace) { setCreationOpen(true); setResumedAuthoringDataset(null); setAuthoringDirty(false); setAuthoringJobActive(false); return }
    setWorkspaceBusyId(workspace.authoring_dataset_id); setError('')
    try {
      const latest = await refreshAuthoring()
      const current = latest.find((item) => item.authoring_dataset_id === workspace.authoring_dataset_id)
      if (!current) throw new Error(t('product.datasets.workspaceMissing'))
      setResumedAuthoringDataset(current)
      setCreationOpen(true)
      setAuthoringDirty(false)
      setAuthoringJobActive(false)
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setWorkspaceBusyId('') }
  }
  const workspaceHasActiveJob = async (workspace: AuthoringDataset) => {
    const id = workspace.authoring_dataset_id
    const [analysis, discovery, generation, quality] = await Promise.all([api.authoringAnalysisJobs(id), api.authoringDiscoveryJobs(id), api.authoringGenerationJobs(id), api.authoringQualityJobs(id)])
    return analysis.some((job) => ['queued', 'running'].includes(job.state)) || discovery.some((job) => ['queued', 'running'].includes(job.state)) || generation.some((job) => ['queued', 'running'].includes(job.state)) || quality.some((job) => ['queued', 'running'].includes(job.state))
  }
  const archiveWorkspace = async (workspace: AuthoringDataset) => {
    setWorkspaceBusyId(workspace.authoring_dataset_id); setError('')
    try { if (await workspaceHasActiveJob(workspace)) { setError(t('product.datasets.activeJobMutationBlocked')); return }; if (!window.confirm(t('product.datasets.archiveConfirm', { name: workspace.source.original_filename }))) return; await api.archiveAuthoringDataset(workspace.authoring_dataset_id); setMessage(t('product.datasets.archived')); await refreshAuthoring() }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setWorkspaceBusyId('') }
  }
  const deleteWorkspace = async (workspace: AuthoringDataset) => {
    setWorkspaceBusyId(workspace.authoring_dataset_id); setError('')
    try { if (await workspaceHasActiveJob(workspace)) { setError(t('product.datasets.activeJobMutationBlocked')); return }; if (!window.confirm(t('product.datasets.deleteConfirm', { name: workspace.source.original_filename }))) return; await api.deleteAuthoringDataset(workspace.authoring_dataset_id); authoringWorkspaceSnapshots.delete(workspace.authoring_dataset_id); setMessage(t('product.datasets.deleted')); await refreshAuthoring() }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setWorkspaceBusyId('') }
  }
  const deleteFormalRelease = async (release: FormalReleaseSummary) => {
    if (!window.confirm(t('product.datasets.formalDeleteConfirm', { version: release.version }))) return
    setDeletingReleaseId(release.release_id); setError('')
    try {
      await api.deleteFormalDataset(release.release_id)
      setMessage(t('product.datasets.formalDeleted'))
      await refresh()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setDeletingReleaseId('')
    }
  }
  const formalCaseKey = (releaseId: string, caseId: string) => `${releaseId}:${caseId}`
  const fetchFormalCaseIndex = (releaseId: string): Promise<FormalReleaseCaseIndexResponse> => {
    const cached = formalCaseIndexCache[releaseId]
    if (cached) return Promise.resolve(cached)
    const inFlight = formalCaseIndexRequests.current[releaseId]
    if (inFlight) return inFlight
    const request = api.formalDatasetCaseIndex(releaseId)
      .then((index) => {
        setFormalCaseIndexCache((current) => current[releaseId] ? current : { ...current, [releaseId]: index })
        return index
      })
      .finally(() => { delete formalCaseIndexRequests.current[releaseId] })
    formalCaseIndexRequests.current[releaseId] = request
    return request
  }
  const fetchFormalCase = (releaseId: string, caseId: string): Promise<FormalCaseContent> => {
    const key = formalCaseKey(releaseId, caseId)
    const cached = formalCaseCache[key]
    if (cached) return Promise.resolve(cached)
    const inFlight = formalCaseRequests.current[key]
    if (inFlight) return inFlight
    const request = api.formalDatasetCase(releaseId, caseId)
      .then((item) => {
        setFormalCaseCache((current) => current[key] ? current : { ...current, [key]: item })
        return item
      })
      .finally(() => { delete formalCaseRequests.current[key] })
    formalCaseRequests.current[key] = request
    return request
  }
  const fetchFormalDocument = (releaseId: string): Promise<FormalDocumentView> => {
    const cached = formalDocumentCache[releaseId]
    if (cached) return Promise.resolve(cached)
    const inFlight = formalDocumentRequests.current[releaseId]
    if (inFlight) return inFlight
    const request = api.formalDatasetDocument(releaseId)
      .then((view) => {
        setFormalDocumentCache((current) => current[releaseId] ? current : { ...current, [releaseId]: view })
        return view
      })
      .finally(() => { delete formalDocumentRequests.current[releaseId] })
    formalDocumentRequests.current[releaseId] = request
    return request
  }
  const selectFormalCase = async (releaseId: string, item: FormalCaseListItem) => {
    const token = formalCaseRequestToken.current + 1
    formalCaseRequestToken.current = token
    const cached = formalCaseCache[formalCaseKey(releaseId, item.case_id)]
    setSelectedFormalCase(cached ?? null)
    setFormalCaseError('')
    if (cached) {
      setCaseLoading(false)
      return
    }
    setCaseLoading(true)
    await yieldToBrowserPaint()
    try {
      const detail = await fetchFormalCase(releaseId, item.case_id)
      if (formalCaseRequestToken.current === token) setSelectedFormalCase(detail)
    } catch (cause) {
      if (formalCaseRequestToken.current === token) setFormalCaseError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      if (formalCaseRequestToken.current === token) setCaseLoading(false)
    }
  }
  const openFormalRelease = async (release: FormalReleaseSummary) => {
    const token = formalReleaseRequestToken.current + 1
    formalReleaseRequestToken.current = token
    formalCaseRequestToken.current += 1
    setSelectedRelease(release)
    const cached = formalCaseIndexCache[release.release_id]
    setFormalCaseIndex(cached ?? null)
    setSelectedFormalCase(null)
    setFormalError('')
    setFormalCaseError('')
    setIndexLoading(false)
    setCaseLoading(false)
    setDocumentView(null)
    setDocumentCase(null)
    setDocumentError('')
    setDocumentHighlightGroups([])
    const openFirstCase = (index: FormalReleaseCaseIndexResponse) => {
      const first = index.cases[0]
      if (first) void selectFormalCase(release.release_id, first)
    }
    if (cached) {
      openFirstCase(cached)
      return
    }
    setIndexLoading(true)
    await yieldToBrowserPaint()
    try {
      const index = await fetchFormalCaseIndex(release.release_id)
      if (formalReleaseRequestToken.current !== token) return
      setFormalCaseIndex(index)
      openFirstCase(index)
    } catch (cause) {
      if (formalReleaseRequestToken.current === token) setFormalError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      if (formalReleaseRequestToken.current === token) setIndexLoading(false)
    }
  }
  const closeFormalRelease = () => {
    formalReleaseRequestToken.current += 1
    formalCaseRequestToken.current += 1
    formalDocumentRequestToken.current += 1
    setSelectedRelease(null)
    setFormalCaseIndex(null)
    setSelectedFormalCase(null)
    setFormalError('')
    setFormalCaseError('')
    setIndexLoading(false)
    setCaseLoading(false)
    setDocumentView(null)
    setDocumentCase(null)
    setDocumentLoading(false)
    setDocumentError('')
  }
  const openFormalDocument = async (item: FormalCaseContent, focusedObjectId?: string) => {
    if (!selectedRelease) return
    // Near-miss and conflicting passages are deliberately retained in the
    // formal Gold record for evaluation.  They are not answer evidence and
    // must never be highlighted as if they supported the answer.
    const evidenceIds = item.gold.evidence
      .filter((evidence) => evidence.canonical && evidence.reachable && ['required', 'supporting'].includes(evidence.role))
      .map((evidence) => evidence.canonical_object_id)
    setDocumentCase(item)
    setDocumentEvidenceIds(focusedObjectId ? [focusedObjectId] : evidenceIds)
    const roleLabels: Record<string, string> = { required: t('product.datasets.roleRequired'), supporting: t('product.datasets.roleSupporting'), conflicting: t('product.datasets.roleConflicting'), near_miss: t('product.datasets.roleNearMiss'), negative_scope: t('product.datasets.roleNegativeScope') }
    setDocumentHighlightGroups(item.gold.evidence
      .filter((evidence) => evidence.canonical && evidence.reachable)
      .map((evidence) => ({ id: evidence.evidence_id, label: roleLabels[evidence.role] ?? evidence.role, tone: evidence.role === 'near_miss' || evidence.role === 'conflicting' ? 'near-miss' : evidence.role === 'negative_scope' ? 'negative' : evidence.role === 'supporting' ? 'context' : 'required', objectIds: [evidence.canonical_object_id] })))
    const cached = formalDocumentCache[selectedRelease.release_id]
    setDocumentView(cached ?? null)
    setDocumentError('')
    if (!cached) {
      const token = formalDocumentRequestToken.current + 1
      formalDocumentRequestToken.current = token
      const request = fetchFormalDocument(selectedRelease.release_id)
      setDocumentLoading(true)
      await yieldToBrowserPaint()
      try {
        const view = await request
        if (formalDocumentRequestToken.current === token) setDocumentView(view)
      } catch (cause) {
        if (formalDocumentRequestToken.current === token) setDocumentError(cause instanceof Error ? cause.message : String(cause))
      } finally {
        if (formalDocumentRequestToken.current === token) setDocumentLoading(false)
      }
    }
  }
  const backToQuestions = () => {
    formalDocumentRequestToken.current += 1
    setDocumentView(null)
    setDocumentCase(null)
    setDocumentEvidenceIds([])
    setDocumentHighlightGroups([])
    setDocumentLoading(false)
    setDocumentError('')
  }
  const authoringStateLabel = (state: string) => ({ uploaded: t('product.authoring.stateUploaded'), analyzed: t('product.authoring.stateAnalyzed'), failed: t('product.datasets.authoringBlocked'), interrupted: t('product.datasets.authoringBlocked'), blocked: t('product.datasets.authoringBlocked'), targets_ready: t('product.datasets.authoringReady'), candidates_ready: t('product.datasets.authoringInReview'), review_required: t('product.datasets.authoringInReview'), approved: t('product.datasets.authoringApproved'), exported: t('product.datasets.authoringExported'), registered: t('product.datasets.immutable'), formal_released: t('product.authoring.formalReleased'), archived: t('product.datasets.archivedState') } as Record<string, string>)[state] ?? state
  const publishedWorkspaceStates = new Set(['registered', 'formal_released'])
  const activeWorkspaces = authoringDatasets.filter((item) => item.state !== 'archived' && item.state !== 'deleted' && !publishedWorkspaceStates.has(item.state))
  const publishedWorkspaces = authoringDatasets.filter((item) => publishedWorkspaceStates.has(item.state))
  const archivedWorkspaces = authoringDatasets.filter((item) => item.state === 'archived')
  const resumableStates = new Set(['uploaded', 'analyzed', 'failed', 'interrupted', 'targets_ready', 'candidates_ready', 'review_required', 'approved', 'blocked', 'exported'])
  const visibleCatalogCount = formalDatasets.releases.length + authoringDatasets.length
  const activeWorkspaceJobs = (datasetId: string): Array<{ kind: AuthoringJobKind; job: AuthoringBackgroundJob }> => {
    const snapshot = authoringJobs[datasetId] ?? {}
    const result: Array<{ kind: AuthoringJobKind; job: AuthoringBackgroundJob }> = []
    for (const kind of ['analysis', 'discovery', 'generation', 'quality'] as const) {
      const job = snapshot[kind]
      if (job && isAuthoringJobActive(job)) result.push({ kind, job })
    }
    return result
  }
  const activityLabel = ({ kind, job }: { kind: AuthoringJobKind; job: AuthoringBackgroundJob }) => {
    const title = kind === 'analysis'
      ? t('product.authoring.analysisJobTitle')
      : kind === 'discovery'
        ? t('product.authoring.discoveryJobTitle')
        : kind === 'generation'
          ? t('product.authoring.batchJobTitle')
          : t('product.authoring.qualityJobTitle')
    const state = job.state === 'queued' ? t('product.datasets.backgroundQueued') : t('product.datasets.backgroundRunning')
    if (kind === 'discovery') {
      const discovery = job as AuthoringDiscoveryJob
      return discovery.target_count > 0
        ? `${title} · ${state} · ${t('product.authoring.discoveryTargetCount', { count: discovery.target_count })}`
        : `${title} · ${state}`
    }
    const progress = authoringJobProgressLabel(job)
    const progressText = progress.total !== null
      ? t('product.datasets.backgroundProgress', { completed: progress.completed, total: progress.total })
      : progress.completed > 0
        ? t('product.datasets.backgroundProcessed', { count: progress.completed })
        : ''
    return [title, state, progressText].filter(Boolean).join(' · ')
  }
  const renderWorkspace = (workspace: AuthoringDataset) => {
    const activities = activeWorkspaceJobs(workspace.authoring_dataset_id)
    const reconciling = authoringReconciling.includes(workspace.authoring_dataset_id)
    const completedAnalysis = authoringJobs[workspace.authoring_dataset_id]?.analysis?.state === 'completed'
    const parsing = activities.some((activity) => activity.kind === 'analysis') || (reconciling && completedAnalysis && ['uploaded', 'failed', 'interrupted'].includes(workspace.state))
    return <article key={workspace.authoring_dataset_id} className="dataset-row dataset-row--workspace">
      <div className="dataset-row__identity"><span className="dataset-row__icon"><FileText size={16} /></span><div><b>{workspace.source.original_filename}</b><small>{authoringStateLabel(workspace.state)} · {parsing ? t('product.datasets.backgroundParsing') : t('product.authoring.recordCount', { count: workspace.analysis.record_count ?? 0 })}</small>{activities.map((activity) => <small className="dataset-row__activity" role="status" key={`${activity.kind}:${activity.job.job_id}`}><RefreshCw size={12} aria-hidden="true" />{activityLabel(activity)}</small>)}{reconciling && <small className="dataset-row__activity" role="status"><RefreshCw size={12} aria-hidden="true" />{t('product.datasets.backgroundSyncing')}</small>}{workspace.failure && <small className="dataset-row__failure">{workspace.failure}</small>}</div></div>
      <div className="dataset-row__actions">
        {resumableStates.has(workspace.state) && <Button variant="quiet" onClick={() => void openCreation(workspace)} disabled={workspaceBusyId === workspace.authoring_dataset_id}>{workspace.state === 'failed' || workspace.state === 'interrupted' ? t('product.datasets.retryWorkspace') : t('product.datasets.continueEditing')}</Button>}
        {workspace.state !== 'archived' && resumableStates.has(workspace.state) && <Button variant="quiet" onClick={() => void archiveWorkspace(workspace)} disabled={workspaceBusyId === workspace.authoring_dataset_id || activities.length > 0 || reconciling}><Archive size={14} />{t('product.datasets.archive')}</Button>}
        {workspace.state === 'archived' && <Button variant="quiet" className="button--danger" onClick={() => void deleteWorkspace(workspace)} disabled={workspaceBusyId === workspace.authoring_dataset_id}><Trash2 size={14} />{t('product.datasets.delete')}</Button>}
      </div>
    </article>
  }
  return <>
    <PageHeader title={t('product.datasets.title')} />
    {message && <p className="product-message"><CheckCircle2 size={15} /> {message}</p>}
    {(error || authoringCatalogError) && <ErrorBanner message={error || authoringCatalogError} />}
    <section className="dataset-quick-create" aria-label={t('product.datasets.createButton')}>
      <button type="button" className="creation-method-card" onClick={() => void openCreation(null)}><WandSparkles size={20} /><span><b>{t('product.authoring.title')}</b></span><ChevronRight size={16} /></button>
    </section>
    <section className="dataset-catalog" aria-label={t('product.datasets.available')}>
      {formalDatasets.releases.length > 0 && <div className="dataset-catalog__group">
        <div className="dataset-catalog__group-title">{t('product.datasets.formalTitle')}</div>
        {formalDatasets.releases.map((release) => <article key={release.release_id} className="dataset-row dataset-row--published">
          <div className="dataset-row__identity">
            <span className="dataset-row__icon"><ShieldCheck size={16} /></span>
            <div><b>{release.name}</b><small>{t('product.datasets.formalDatasetLabel')} · {t('product.datasets.releaseVersion', { version: release.version })} · {t('product.datasets.releaseSummary', { cases: release.case_count, answers: release.gold_count })}</small></div>
          </div>
          <div className="dataset-row__actions">
            <Button variant="quiet" onClick={() => void openFormalRelease(release)}>{t('product.datasets.viewDetails')}</Button>
            <Button variant="quiet" className="button--danger" onClick={() => void deleteFormalRelease(release)} disabled={deletingReleaseId === release.release_id}><Trash2 size={14} />{t('product.datasets.delete')}</Button>
          </div>
        </article>)}
      </div>}
      {activeWorkspaces.length > 0 && <div className="dataset-catalog__group"><div className="dataset-catalog__group-title">{t('product.datasets.editingTitle')}</div>{activeWorkspaces.map(renderWorkspace)}</div>}
      {publishedWorkspaces.length > 0 && <details className="dataset-catalog__group dataset-catalog__archived"><summary>{t('product.datasets.publishedProvenanceTitle')} · {t('product.datasets.archivedCount', { count: publishedWorkspaces.length })}</summary>{publishedWorkspaces.map(renderWorkspace)}</details>}
      {archivedWorkspaces.length > 0 && <details className="dataset-catalog__group dataset-catalog__archived"><summary>{t('product.datasets.archivedTitle')} · {t('product.datasets.archivedCount', { count: archivedWorkspaces.length })}</summary>{archivedWorkspaces.map(renderWorkspace)}</details>}
      {visibleCatalogCount === 0 && <p className="dataset-catalog__empty">{t('product.datasets.empty')}</p>}
    </section>
    {creationOpen && <Modal
      className="dataset-creation-modal"
      title={resumedAuthoringDataset?.source.original_filename || t('product.authoring.title')}
      closeLabel={t('product.datasets.closeCreation')}
      onClose={closeCreation}
    >
      <div className="creation-flow">
        <DocumentAuthoring initialDataset={resumedAuthoringDataset} authoritativeDataset={resumedAuthoringDataset ? authoringDatasets.find((item) => item.authoring_dataset_id === resumedAuthoringDataset.authoring_dataset_id) ?? null : null} jobSnapshots={authoringJobs} onDirtyChange={setAuthoringDirty} onJobActiveChange={setAuthoringJobActive} onJobsObserved={observeAuthoringJobs} onForegroundDatasetChange={setForegroundAuthoringDataset} onChanged={handleAuthoringChanged} onRegistered={async () => { setAuthoringDirty(false); await refreshAll(); closeCreation(true) }} />
      </div>
    </Modal>}
    {selectedRelease && <Modal className="formal-release-modal" title={t('product.datasets.formalDatasetTitle', { version: selectedRelease.version })} closeLabel={t('product.datasets.detailModalClose')} onClose={closeFormalRelease}>{indexLoading && <div className="formal-loading"><span className="loading__bar" /><p>{t('product.datasets.loadingDetails')}</p></div>}{formalError && <ErrorBanner message={formalError} />}{documentCase && documentView && <FormalDocumentViewer view={documentView} evidenceIds={documentEvidenceIds} highlightGroups={documentHighlightGroups} onBack={backToQuestions} sourceUrl={api.formalDatasetSourceUrl(selectedRelease.release_id)} nativeUrl={api.formalDatasetNativeDocumentUrl(selectedRelease.release_id)} />}{documentCase && !documentView && documentLoading && <div className="formal-loading"><span className="loading__bar" /><p>{t('product.datasets.loadingDocument')}</p></div>}{documentCase && !documentView && documentError && <div className="formal-document-error"><ErrorBanner message={documentError} /><Button variant="quiet" onClick={backToQuestions}>{t('product.datasets.backToQuestions')}</Button></div>}{formalCaseIndex && !documentCase && <FormalReleaseDetails index={formalCaseIndex} selectedCase={selectedFormalCase} loading={caseLoading} error={formalCaseError} onSelect={(item) => void selectFormalCase(selectedRelease.release_id, item)} onViewDocument={openFormalDocument} />}</Modal>}
  </>
}

function FormalReleaseDetails({ index, selectedCase, loading, error, onSelect, onViewDocument }: { index: FormalReleaseCaseIndexResponse; selectedCase: FormalCaseContent | null; loading: boolean; error: string; onSelect: (item: FormalCaseListItem) => void; onViewDocument: (item: FormalCaseContent, focusedObjectId?: string) => void }) {
  const { t } = useLocale()
  const selectedId = selectedCase?.case_id
  const selectedIndex = selectedId ? index.cases.findIndex((item) => item.case_id === selectedId) : -1
  return <div className="formal-release-reader"><aside className="formal-case-directory" aria-label={t('product.datasets.caseDirectory')}><header><span>{t('product.datasets.caseDirectory')}</span><b>{t('product.datasets.caseCount', { count: index.cases.length })}</b></header><nav>{index.cases.map((item, itemIndex) => <button key={item.case_id} type="button" className={item.case_id === selectedId ? 'active' : ''} onClick={() => onSelect(item)}><span>{String(itemIndex + 1).padStart(2, '0')}</span><div><b>{item.question}</b><small>{item.language}</small></div></button>)}</nav></aside><section className="formal-case-inspector">{loading ? <div className="formal-loading formal-loading--compact"><span className="loading__bar" /><p>{t('product.datasets.loadingQuestion')}</p></div> : error ? <ErrorBanner message={error} /> : selectedCase ? <FormalCaseDetails item={selectedCase} index={selectedIndex} answerText={(value) => value === null ? t('common.none') : Array.isArray(value) ? value.join(' · ') : value} onViewDocument={onViewDocument} /> : <p className="field-note">{t('product.datasets.noQuestionSelected')}</p>}</section></div>
}

function FormalCaseDetails({ item, index, answerText, onViewDocument }: { item: FormalCaseContent; index: number; answerText: (value: string | string[] | null) => string; onViewDocument: (item: FormalCaseContent, focusedObjectId?: string) => void }) {
  const { t } = useLocale()
  const language = item.language.toLowerCase().startsWith('zh') ? t('product.datasets.languageZh') : item.language.toLowerCase().startsWith('en') ? t('product.datasets.languageEn') : item.language
  const isUnanswerable = item.gold.answer.kind === 'abstain'
  const answerEvidence = item.gold.evidence.filter((evidence) => evidence.role === 'required' || evidence.role === 'supporting')
  const contrastGroups = (['near_miss', 'conflicting', 'negative_scope'] as const)
    .map((role) => ({ role, evidence: item.gold.evidence.filter((entry) => entry.role === role) }))
    .filter((group) => group.evidence.length > 0)
  const acceptedAnswers = distinctAcceptedAnswers(item.gold.answer)
  return <details className="formal-case" open>
    <summary><span className="formal-case-number">{String(index + 1).padStart(2, '0')}</span><span className="formal-case-summary"><b>{item.question}</b><small>{language}</small></span></summary>
    <div className="formal-case-body">
      <section className={isUnanswerable ? 'formal-answer formal-answer--unanswerable' : 'formal-answer'}><span className="formal-section-label">{t('product.datasets.detailAnswer')}</span><p>{isUnanswerable ? t('product.datasets.unanswerableAnswer') : answerText(item.gold.answer.canonical)}</p>{!isUnanswerable && acceptedAnswers.length > 0 && <small>{t('product.datasets.detailAcceptedValues')}: {acceptedAnswers.join(' · ')}</small>}</section>
      <section className="formal-evidence">{answerEvidence.length === 0 && <p className="field-note">{t('product.datasets.detailNoEvidence')}</p>}<div className="formal-evidence-list">{answerEvidence.map((evidence, evidenceIndex) => <FormalEvidenceDetails key={evidence.evidence_id} evidence={evidence} index={evidenceIndex} onViewDocument={() => onViewDocument(item, evidence.canonical_object_id)} />)}</div>{contrastGroups.map((group) => <details className={`formal-near-miss formal-near-miss--${group.role}`} key={group.role}><summary>{t((group.role === 'near_miss' ? 'product.datasets.nearMissTitle' : group.role === 'conflicting' ? 'product.datasets.conflictingTitle' : 'product.datasets.negativeScopeTitle') as MessageKey)}</summary><p>{t('product.datasets.contrastEvidenceHint')}</p>{group.evidence.map((evidence, evidenceIndex) => <FormalEvidenceDetails key={evidence.evidence_id} evidence={evidence} index={evidenceIndex} onViewDocument={() => onViewDocument(item, evidence.canonical_object_id)} />)}</details>)}</section>
    </div>
  </details>
}

function FormalEvidenceDetails({ evidence, index, onViewDocument }: { evidence: FormalEvidence; index: number; onViewDocument: () => void }) {
  const { t } = useLocale()
  const canonical = evidence.canonical
  const label = ({ required: t('product.datasets.roleRequired'), supporting: t('product.datasets.roleSupporting'), conflicting: t('product.datasets.roleConflicting'), near_miss: t('product.datasets.roleNearMiss'), negative_scope: t('product.datasets.roleNegativeScope') } as Record<string, string>)[evidence.role] ?? t('product.datasets.detailEvidence')
  const isTable = canonical?.object_type === 'table'
  return <article className={`formal-evidence-item formal-evidence-item--${evidence.role}`}><header className="formal-evidence-item__header"><div className="formal-evidence-item__title"><span className="formal-evidence-number">{t('product.datasets.detailEvidenceNumber', { index: index + 1 })}</span><b>{label}</b></div>{canonical && evidence.reachable && <Button variant="quiet" onClick={onViewDocument}><Eye size={14} />{t('product.datasets.viewDocumentShort')}</Button>}</header>{!canonical ? <p className="formal-evidence-unavailable">{t('product.datasets.detailCanonicalUnavailable')}</p> : <div className="formal-evidence-item__body"><p className="formal-evidence-quote">{isTable ? t('product.datasets.tableEvidenceHint') : canonical.canonical_value ?? t('common.none')}</p></div>}</article>
}

const documentPageBudget = 42

function documentBlockWeight(block: FormalDocumentView['blocks'][number]): number {
  if (block.kind === 'table') {
    const characters = block.cells.reduce((total, cell) => total + cell.text.length, 0)
    return Math.max(5, Math.ceil(characters / 260) + 3)
  }
  return Math.max(block.heading_level ? 2 : 1, Math.ceil(block.text.length / 180))
}

function paginateDocumentBlocks(blocks: FormalDocumentView['blocks']): FormalDocumentView['blocks'][] {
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

type EvidenceHighlightGroup = {
  id: string
  label: string
  tone: 'required' | 'context' | 'near-miss' | 'negative'
  objectIds: string[]
}

export type DocumentEvidenceLocation = {
  blockId: string
  objectId: string
  targetRef: string
  kind: 'cell' | 'block'
}

const documentBlockRef = (blockId: string) => `block:${blockId}`
const documentCellRef = (blockId: string, row: number, column: number) => `cell:${blockId}:${row}:${column}`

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

function AuthoringSourcePreview({ preview, loading }: { preview?: AuthoringTargetPreview; loading?: boolean }) {
  const { t } = useLocale()
  const sourceTypeLabel = (item: AuthoringTargetPreview['source'][number]) => item.object_type === 'cell' || item.object_type === 'logical_cell'
    ? t('product.authoring.sourceTableCell')
    : item.object_type === 'block' || item.object_type === 'text_span'
      ? t('product.authoring.sourceParagraph')
      : t('product.authoring.sourceExcerpt')
  if (loading) return <div className="authoring-source-preview authoring-source-preview--loading"><span className="loading__bar" />{t('product.authoring.sourcePreviewLoading')}</div>
  if (!preview) return null
  const items = (values: AuthoringTargetPreview['source'], prefix: string) => values.map((item, index) => <article className="authoring-source-preview__item" key={`${prefix}-${item.object_type}-${index}`}><small>{sourceTypeLabel(item)}{item.table?.header_path.length ? ` · ${item.table.header_path.join(' / ')}` : ''}</small><p>{item.text || t('common.none')}</p></article>)
  return <div className="authoring-source-preview">{items(preview.source, 'source')}{preview.context.length > 0 && <div className="authoring-source-preview__context"><small>{t('product.authoring.sourceTableContext')}</small>{items(preview.context, 'context')}</div>}</div>
}

function DocumentAuthoring({ onRegistered, onChanged, onDirtyChange, onJobActiveChange, onJobsObserved, onForegroundDatasetChange, initialDataset = null, authoritativeDataset = null, jobSnapshots = {} }: {
  onRegistered: () => Promise<void>
  onChanged?: () => Promise<void>
  onDirtyChange?: (dirty: boolean) => void
  onJobActiveChange?: (active: boolean) => void
  onJobsObserved?: (datasetId: string, jobs: AuthoringJobLists) => void
  onForegroundDatasetChange?: (datasetId: string | null) => void
  initialDataset?: AuthoringDataset | null
  authoritativeDataset?: AuthoringDataset | null
  jobSnapshots?: AuthoringJobSnapshots
}) {
  const { locale, t } = useLocale()
  const [dataset, setDataset] = useState<AuthoringDataset | null>(initialDataset)
  const [targets, setTargets] = useState<AuthoringTarget[]>([])
  const [candidates, setCandidates] = useState<AuthoringCandidate[]>([])
  const [workspaceLoading, setWorkspaceLoading] = useState(Boolean(initialDataset))
  const [manualTargetId, setManualTargetId] = useState('')
  const [manualQuestion, setManualQuestion] = useState('')
  const [manualCandidateAnswer, setManualCandidateAnswer] = useState('')
  const [edits, setEdits] = useState<Record<string, string>>({})
  const [answerEdits, setAnswerEdits] = useState<Record<string, string>>({})
  const [answerDrafts, setAnswerDrafts] = useState<Record<string, string>>({})
  const [targetPreviews, setTargetPreviews] = useState<Record<string, AuthoringTargetPreview>>({})
  const [expandedSourceIds, setExpandedSourceIds] = useState<Record<string, boolean>>({})
  const [previewLoadingIds, setPreviewLoadingIds] = useState<Record<string, boolean>>({})
  const [generationCount, setGenerationCount] = useState(3)
  const [generationCapability, setGenerationCapability] = useState('all')
  const [authoringModelProvider, setAuthoringModelProvider] = useState<'ollama' | 'remote'>('ollama')
  const [generationJob, setGenerationJob] = useState<AuthoringGenerationJob | null>(null)
  const [analysisJob, setAnalysisJob] = useState<AuthoringAnalysisJob | null>(null)
  const [analysisElapsedSeconds, setAnalysisElapsedSeconds] = useState(0)
  const [discoveryJob, setDiscoveryJob] = useState<AuthoringDiscoveryJob | null>(null)
  const [discoveryElapsedSeconds, setDiscoveryElapsedSeconds] = useState(0)
  const [reviewer, setReviewer] = useState('local-reviewer')
  const [targetSearch, setTargetSearch] = useState('')
  const [manualTargetSearch, setManualTargetSearch] = useState('')
  const [targetWindowOffset, setTargetWindowOffset] = useState(0)
  const [manualTargetWindowOffset, setManualTargetWindowOffset] = useState(0)
  const [admissionTargetId, setAdmissionTargetId] = useState('')
  const [admissionReasons, setAdmissionReasons] = useState<Record<string, string>>({})
  const [targetAdmissionMode, setTargetAdmissionMode] = useState<'strict' | 'advanced'>('strict')
  const [batchAdmissionTargetIds, setBatchAdmissionTargetIds] = useState<string[]>([])
  const [batchAdmissionReason, setBatchAdmissionReason] = useState('')
  const [correctionTargetId, setCorrectionTargetId] = useState('')
  const [correctionTargetSearch, setCorrectionTargetSearch] = useState('')
  const [correctionTargetWindowOffset, setCorrectionTargetWindowOffset] = useState(0)
  const [correctionReason, setCorrectionReason] = useState('')
  const [reassessmentSummary, setReassessmentSummary] = useState<AuthoringTargetReassessment['summary'] | null>(null)
  const [qualityJob, setQualityJob] = useState<AuthoringQualityJob | null>(null)
  const [qualityAssessments, setQualityAssessments] = useState<Record<string, CandidateQualityAssessment[]>>({})
  const [qualityLoadingIds, setQualityLoadingIds] = useState<Record<string, boolean>>({})
  const [qualityReasons, setQualityReasons] = useState<Record<string, string>>({})
  const [qualityDimensions, setQualityDimensions] = useState<Record<string, Partial<Record<QualityDimension, boolean>>>>({})
  const [alternativeReviews, setAlternativeReviews] = useState<Record<string, AlternativeReviewDraft>>({})
  const [resolutionEdits, setResolutionEdits] = useState<Record<string, AuthoringResolution>>({})
  const [releaseName, setReleaseName] = useState('')
  const [releaseVersion, setReleaseVersion] = useState('1.0.0')
  const [busy, setBusy] = useState(false)
  const [authoringDocument, setAuthoringDocument] = useState<FormalDocumentView | null>(null)
  const [documentEvidenceIds, setDocumentEvidenceIds] = useState<string[]>([])
  const [documentHighlightGroups, setDocumentHighlightGroups] = useState<EvidenceHighlightGroup[]>([])
  const [documentOpen, setDocumentOpen] = useState(false)
  const [documentLoading, setDocumentLoading] = useState(false)
  const [documentError, setDocumentError] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const authoringDocumentRequest = useRef<{ datasetId: string; promise: Promise<FormalDocumentView> } | null>(null)
  const authoringDocumentRequestToken = useRef(0)
  useEffect(() => { setReassessmentSummary(null) }, [dataset?.authoring_dataset_id])
  const authorizeModelAction = (provider: 'ollama' | 'remote'): { remoteConsent: boolean } | null => {
    if (provider === 'remote' && !window.confirm(t('product.authoring.remoteConsentConfirm'))) return null
    return { remoteConsent: provider === 'remote' }
  }
  const stateLabel = (state: string) => ({ uploaded: t('product.authoring.stateUploaded'), analyzed: t('product.authoring.stateAnalyzed'), targets_ready: t('product.datasets.authoringReady'), candidates_ready: t('product.datasets.authoringInReview'), review_required: t('product.datasets.authoringInReview'), answer_resolved: t('product.authoring.answerResolved'), draft: t('product.authoring.candidateDraft'), approved: t('product.datasets.authoringApproved'), rejected: t('product.authoring.candidateRejected'), blocked: t('product.authoring.candidateBlocked'), exported: t('product.datasets.authoringExported'), registered: t('product.datasets.immutable'), formal_released: t('product.authoring.formalReleased'), archived: t('product.datasets.archivedState') } as Record<string, string>)[state] ?? state
  const targetLabel = (capability: string) => ({ table_lookup: t('product.authoring.targetTable'), single_document_retrieval: t('product.authoring.targetFact'), cross_section_relation: t('product.authoring.targetCrossSection'), negative_candidate: t('product.authoring.targetNegative'), version_or_authority_relation: t('product.authoring.targetVersion') } as Record<string, string>)[capability] ?? t('product.authoring.targetSource')
  const targetRationale = (rationale: string) => {
    const key = authoringTargetRationaleMessageKey(rationale)
    return key ? t(key) : rationale
  }
  const admissionAssessmentReason = (assessment: AuthoringTarget['admission_assessments'][number]) => {
    if (assessment.audit_method !== 'AUTOMATED_STRUCTURAL') return assessment.reason
    const summary = assessment.assessment_result === 'FAIL'
      ? t('product.authoring.admissionSummary.failed')
      : assessment.assessment_result === 'REVIEW'
        ? t('product.authoring.admissionSummary.review')
        : t('product.authoring.admissionSummary.passed')
    const reasons = assessment.reason_codes.map((code) => {
      const key = authoringAdmissionReasonMessageKey(code)
      return key ? t(key) : code
    })
    return reasons.length ? `${summary}：${reasons.join('；')}` : summary
  }
  const targetCategory = (capability: string) => ['table_lookup', 'single_document_retrieval', 'cross_section_relation', 'negative_candidate', 'version_or_authority_relation'].includes(capability) ? capability : 'source'
  const targetLocation = (target: AuthoringTarget) => target.capability === 'table_lookup' ? t('product.authoring.targetTableLocation') : target.capability === 'cross_section_relation' ? t('product.authoring.targetCrossSectionLocation') : t('product.authoring.targetTextLocation')
  const answerText = (candidate: AuthoringCandidate) => {
    return canonicalAnswerEditorText(candidate.answer_evidence)
  }
  const gateSummary = (candidate: AuthoringCandidate) => {
    if (!candidate.gates.length) return t('product.authoring.notResolved')
    const failures = candidate.gates.filter((gate) => gate.status === 'FAIL').length
    const flags = candidate.gates.filter((gate) => gate.status === 'FLAG').length
    if (failures) return t('product.authoring.checkFailed', { count: failures })
    if (flags) return t('product.authoring.checkReview', { count: flags })
    return t('product.authoring.checkPassed')
  }
  const gateStatusLabel = (status: AuthoringCandidate['gates'][number]['status']) => ({ PASS: t('product.authoring.gateStatusPass'), FLAG: t('product.authoring.gateStatusFlag'), FAIL: t('product.authoring.gateStatusFail') })[status]
  const gateLabel = (gateId: string) => {
    const labels: Record<string, MessageKey> = {
      source_evidence_digest_match: 'product.authoring.gate.sourceEvidenceDigest',
      title_file_object_id_leakage: 'product.authoring.gate.identityLeakage',
      answer_leakage: 'product.authoring.gate.answerLeakage',
      duplicate_template_overlap: 'product.authoring.gate.duplicateOverlap',
      locator_witness_round_trip: 'product.authoring.gate.sourceLocator',
      target_primary_evidence_alignment: 'product.authoring.gate.primaryEvidenceAlignment',
      table_recomputation: 'product.authoring.gate.tableRecomputation',
      negative_absence: 'product.authoring.gate.negativeScope',
      single_block_shortcut: 'product.authoring.gate.singleBlockShortcut',
      multi_hop_removal: 'product.authoring.gate.multiHopRemoval',
      export_representability: 'product.authoring.gate.exportRepresentability',
      runtime_evidence_representability: 'product.authoring.gate.runtimeRepresentability',
      alternative_answers: 'product.authoring.gate.alternativeAnswers',
    }
    return labels[gateId] ? t(labels[gateId]) : t('product.authoring.gateUnknown')
  }
  const answerKindOptions: Array<{ value: AuthoringResolution['answer_kind']; label: string }> = [
    { value: 'text', label: t('product.authoring.answerKindText') },
    { value: 'numeric', label: t('product.authoring.answerKindNumeric') },
    { value: 'formula', label: t('product.authoring.answerKindFormula') },
    { value: 'set', label: t('product.authoring.answerKindSet') },
    { value: 'abstain', label: t('product.authoring.answerKindAbstain') },
  ]
  const assessmentSourceLabel = (method: CandidateQualityAssessment['audit_method']) => ({ AUTOMATED_STRUCTURAL: t('product.authoring.assessmentRuleBased'), LLM_ASSISTED_SEMANTIC: t('product.authoring.assessmentLlmAssisted'), HUMAN_VERIFIED: t('product.authoring.assessmentHumanVerified') })[method]
  const qualityReasonSummary = (reason: string): string => {
    if (locale !== 'zh-CN') return reason
    if (reason === 'semantic quality requires independent human verification') return t('product.authoring.reasonSemanticVerification')
    if (reason === 'deterministic structure is necessary but semantic admission remains human-owned') return t('product.authoring.reasonHumanOwned')
    if (reason === 'no alternative evidence was found; this does not prove completeness') return t('product.authoring.reasonNoAlternativeNotProof')
    if (reason === 'answer/evidence maps to Bundle 2.0') return t('product.authoring.reasonBundleRepresentable')
    if (reason === 'answer/evidence cannot be faithfully exported') return t('product.authoring.reasonBundleNotRepresentable')
    if (reason === 'no exact or normalized duplicate; SEMANTIC_DUPLICATE requires intent + expected answer + evidence capability review') return t('product.authoring.reasonNoDeterministicDuplicate')
    const alternatives = reason.match(/^(\d+) alternative evidence candidate\(s\) require review$/)
    if (alternatives) return t('product.authoring.reasonAlternativeReview', { count: alternatives[1] })
    const structuralGates = reason.match(/^candidate failed structural gates:\s*(.+)$/)
    if (structuralGates) return t('product.authoring.reasonStructuralGates', { gates: structuralGates[1] })
    const discoveryMethods = reason.match(/^candidate discovered from\s+(.+)$/)
    if (discoveryMethods) return t('product.authoring.reasonAlternativeDiscovered', { methods: discoveryMethods[1] })
    return t('product.authoring.reasonSeeTechnicalDetails')
  }
  const qualityForPresentation = (assessment: CandidateQualityAssessment | null): CandidateQualityAssessment | null => {
    if (!assessment || locale !== 'zh-CN') return assessment
    const rawReasons = [
      assessment.overall_reason,
      ...assessment.findings.map((finding) => `${finding.dimension}: ${finding.reason}`),
      ...assessment.alternative_candidates.map((alternative) => `${alternative.alternative_id}: ${alternative.rationale}`),
    ]
    return {
      ...assessment,
      overall_reason: qualityReasonSummary(assessment.overall_reason),
      findings: assessment.findings.map((finding) => ({ ...finding, reason: qualityReasonSummary(finding.reason) })),
      alternative_candidates: assessment.alternative_candidates.map((alternative) => ({ ...alternative, rationale: qualityReasonSummary(alternative.rationale) })),
      assessor_identity: `${assessment.assessor_identity}\n\n${t('product.authoring.rawReasonDetails')}\n${rawReasons.join('\n')}`,
    }
  }
  const currentTargets = useMemo(() => targets.filter((target) => !target.superseded_by_target_id), [targets])
  const usableTargets = useMemo(() => generationEligibleTargets(currentTargets), [currentTargets])
  const pendingTargets = useMemo(() => currentTargets.filter((target) => target.admission_state === 'PENDING'), [currentTargets])
  const terminalTargets = useMemo(() => currentTargets.filter((target) => target.admission_state !== 'PENDING'), [currentTargets])
  const historicalTargets = useMemo(() => targets.filter((target) => Boolean(target.superseded_by_target_id)), [targets])
  const pendingTargetMatches = useMemo(() => matchingAuthoringTargets(pendingTargets, targetSearch), [pendingTargets, targetSearch])
  const manualTargetMatches = useMemo(() => matchingAuthoringTargets(usableTargets, manualTargetSearch), [manualTargetSearch, usableTargets])
  const correctionTargetMatches = useMemo(() => matchingAuthoringTargets(terminalTargets, correctionTargetSearch), [correctionTargetSearch, terminalTargets])
  const pendingTargetWindow = useMemo(() => visibleTargetWindow(pendingTargets, targetSearch, TARGET_WINDOW_SIZE, targetWindowOffset), [pendingTargets, targetSearch, targetWindowOffset])
  const manualTargetWindow = useMemo(() => visibleTargetWindow(usableTargets, manualTargetSearch, TARGET_WINDOW_SIZE, manualTargetWindowOffset), [manualTargetSearch, manualTargetWindowOffset, usableTargets])
  const correctionTargetWindow = useMemo(() => visibleTargetWindow(terminalTargets, correctionTargetSearch, TARGET_WINDOW_SIZE, correctionTargetWindowOffset), [correctionTargetSearch, correctionTargetWindowOffset, terminalTargets])
  const targetCapabilities = useMemo(() => [...new Set(usableTargets.map((target) => targetCategory(target.capability)))], [usableTargets])
  const targetGroups = useMemo(() => targetCapabilities.map((capability) => ({ capability, targets: usableTargets.filter((target) => targetCategory(target.capability) === capability) })), [targetCapabilities, usableTargets])
  const targetById = useMemo(() => new Map(targets.map((target) => [target.target_id, target])), [targets])
  const manualTarget = selectedTargetInWindow(manualTargetWindow, manualTargetId)
  const admissionTarget = selectedTargetInWindow(pendingTargetWindow, admissionTargetId)
  const correctionTarget = selectedTargetInWindow(correctionTargetWindow, correctionTargetId)
  useEffect(() => { setTargetWindowOffset(0) }, [targetSearch])
  useEffect(() => { setManualTargetWindowOffset(0) }, [manualTargetSearch])
  useEffect(() => { setCorrectionTargetWindowOffset(0) }, [correctionTargetSearch])
  useEffect(() => {
    if (targetWindowOffset < pendingTargetMatches.length) return
    setTargetWindowOffset(Math.max(0, Math.floor(Math.max(0, pendingTargetMatches.length - 1) / TARGET_WINDOW_SIZE) * TARGET_WINDOW_SIZE))
  }, [pendingTargetMatches.length, targetWindowOffset])
  useEffect(() => {
    if (manualTargetWindowOffset < manualTargetMatches.length) return
    setManualTargetWindowOffset(Math.max(0, Math.floor(Math.max(0, manualTargetMatches.length - 1) / TARGET_WINDOW_SIZE) * TARGET_WINDOW_SIZE))
  }, [manualTargetMatches.length, manualTargetWindowOffset])
  useEffect(() => {
    if (correctionTargetWindowOffset < correctionTargetMatches.length) return
    setCorrectionTargetWindowOffset(Math.max(0, Math.floor(Math.max(0, correctionTargetMatches.length - 1) / TARGET_WINDOW_SIZE) * TARGET_WINDOW_SIZE))
  }, [correctionTargetMatches.length, correctionTargetWindowOffset])
  useEffect(() => {
    setBatchAdmissionTargetIds((current) => current.filter((targetId) => pendingTargets.some((target) => target.target_id === targetId)))
  }, [pendingTargets])
  useEffect(() => {
    const nextId = correctionTarget?.target_id ?? ''
    if (nextId !== correctionTargetId) setCorrectionTargetId(nextId)
  }, [correctionTarget?.target_id, correctionTargetId])
  // Discovery fallback metadata describes how targets were found; it must not
  // silently remove question types from a resumed workspace. The configured
  // generation provider decides whether a selected type can be generated.
  const automaticTargets = usableTargets
  const generationCategories = useMemo(() => [...new Set(automaticTargets.map((target) => targetCategory(target.capability)))], [automaticTargets])
  const generatedTargetIds = useMemo(() => new Set(candidates.filter((candidate) => candidate.state !== 'rejected').map((candidate) => candidate.target_id)), [candidates])
  const generationPool = useMemo(() => automaticTargets.filter((target) => !generatedTargetIds.has(target.target_id) && (generationCapability === 'all' || targetCategory(target.capability) === generationCapability)), [automaticTargets, generatedTargetIds, generationCapability])
  const generationLimit = generationPool.length
  const requestedGenerationCount = generationLimit ? Math.min(Math.max(1, generationCount), generationLimit) : 0
  const generationJobActive = Boolean(generationJob && ['queued', 'running'].includes(generationJob.state))
  const analysisJobActive = Boolean(analysisJob && ['queued', 'running'].includes(analysisJob.state))
  const discoveryJobActive = Boolean(discoveryJob && ['queued', 'running'].includes(discoveryJob.state))
  const qualityJobActive = Boolean(qualityJob && ['queued', 'running'].includes(qualityJob.state))
  const anyAuthoringJobActive = analysisJobActive || discoveryJobActive || generationJobActive || qualityJobActive
  useEffect(() => { onJobActiveChange?.(anyAuthoringJobActive) }, [anyAuthoringJobActive, onJobActiveChange])
  useEffect(() => {
    onForegroundDatasetChange?.(dataset?.authoring_dataset_id ?? null)
    return () => onForegroundDatasetChange?.(null)
  }, [dataset?.authoring_dataset_id, onForegroundDatasetChange])
  useEffect(() => {
    if (!dataset || !analysisJob) return
    onJobsObserved?.(dataset.authoring_dataset_id, { analysis: [analysisJob] })
  }, [analysisJob, dataset?.authoring_dataset_id, onJobsObserved])
  useEffect(() => {
    if (!dataset || !discoveryJob) return
    onJobsObserved?.(dataset.authoring_dataset_id, { discovery: [discoveryJob] })
  }, [dataset?.authoring_dataset_id, discoveryJob, onJobsObserved])
  useEffect(() => {
    if (!dataset || !generationJob) return
    onJobsObserved?.(dataset.authoring_dataset_id, { generation: [generationJob] })
  }, [dataset?.authoring_dataset_id, generationJob, onJobsObserved])
  useEffect(() => {
    if (!dataset || !qualityJob) return
    onJobsObserved?.(dataset.authoring_dataset_id, { quality: [qualityJob] })
  }, [dataset?.authoring_dataset_id, onJobsObserved, qualityJob])
  const generationProgress = generationJobProgress(generationJob)
  const generationJobSucceeded = generationProgress.succeeded
  const generationJobFailed = generationProgress.failed
  const qualityProgress = qualityJobProgress(qualityJob)
  const qualityRetryable = Boolean(qualityJob?.items.some((item) => ['failed', 'cancelled'].includes(item.state)))
  const hasUnsavedChanges = Boolean(
    manualQuestion.trim() || manualCandidateAnswer.trim() ||
    Object.values(answerDrafts).some((value) => value.trim()) ||
    Object.values(edits).some((value) => value.trim()) ||
    Object.values(answerEdits).some((value) => value.trim()) ||
    Object.keys(resolutionEdits).length ||
    Object.values(admissionReasons).some((value) => value.trim()) ||
    Object.values(qualityReasons).some((value) => value.trim()) ||
    Object.values(qualityDimensions).some((values) => Object.values(values).some(Boolean)) ||
    Object.values(alternativeReviews).some((values) => Object.values(values).some((value) => value.reason.trim() || value.decision)) ||
    Boolean(dataset && (
      releaseName !== defaultAuthoringReleaseName(dataset.source.original_filename) ||
      releaseVersion !== '1.0.0'
    ))
  )
  useEffect(() => { onDirtyChange?.(hasUnsavedChanges) }, [hasUnsavedChanges, onDirtyChange])
  useEffect(() => {
    if (!hasUnsavedChanges) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [hasUnsavedChanges])
  const fetchAuthoringDocument = useCallback((datasetId: string): Promise<FormalDocumentView> => {
    const cached = authoringDocumentRequest.current
    if (cached?.datasetId === datasetId) return cached.promise
    const request = api.authoringDocument(datasetId)
    authoringDocumentRequest.current = { datasetId, promise: request }
    void request.catch(() => {
      if (authoringDocumentRequest.current?.promise === request) authoringDocumentRequest.current = null
    })
    return request
  }, [])
  useEffect(() => {
    if (!authoritativeDataset || dataset?.authoring_dataset_id !== authoritativeDataset.authoring_dataset_id) return
    const currentSignature = `${dataset.state}:${dataset.updated_at}:${dataset.analysis.record_count ?? ''}`
    const authoritativeSignature = `${authoritativeDataset.state}:${authoritativeDataset.updated_at}:${authoritativeDataset.analysis.record_count ?? ''}`
    if (currentSignature !== authoritativeSignature) setDataset(authoritativeDataset)
  }, [authoritativeDataset, dataset?.analysis.record_count, dataset?.authoring_dataset_id, dataset?.state, dataset?.updated_at])
  const observedJobs = dataset ? jobSnapshots[dataset.authoring_dataset_id] : undefined
  useEffect(() => {
    if (!observedJobs) return
    const preferObserved = <T extends AuthoringBackgroundJob>(current: T | null, observed: T | null | undefined): T | null => {
      if (!observed) return current
      if (!current || observed.job_id === current.job_id || observed.requested_at >= current.requested_at) return observed
      return current
    }
    setAnalysisJob((current) => preferObserved(current, observedJobs.analysis))
    setDiscoveryJob((current) => preferObserved(current, observedJobs.discovery))
    setGenerationJob((current) => preferObserved(current, observedJobs.generation))
    setQualityJob((current) => preferObserved(current, observedJobs.quality))
  }, [observedJobs])
  const refreshGenerationJobs = useCallback(async (datasetId: string) => {
    const jobs = await api.authoringGenerationJobs(datasetId)
    const next = visibleGenerationJob(jobs)
    setGenerationJob(next)
    return next
  }, [])
  const refreshDiscoveryJobs = useCallback(async (datasetId: string) => {
    const jobs = await api.authoringDiscoveryJobs(datasetId)
    const next = visibleDiscoveryJob(jobs)
    setDiscoveryJob(next)
    return next
  }, [])
  useEffect(() => {
    if (!initialDataset) return
    const datasetId = initialDataset.authoring_dataset_id
    const cached = authoringWorkspaceSnapshots.get(datasetId)
    setDataset(initialDataset)
    setReleaseName(defaultAuthoringReleaseName(initialDataset.source.original_filename))
    setTargets(cached?.targets ?? [])
    setCandidates(cached?.candidates ?? [])
    setGenerationJob(null)
    setAnalysisJob(null)
    setDiscoveryJob(null)
    setQualityJob(null)
    setWorkspaceLoading(!cached)
    setTargetPreviews({})
    setExpandedSourceIds({})
    setAnswerDrafts({})
    setEdits({})
    setAnswerEdits({})
    setResolutionEdits({})
    setAdmissionReasons({})
    setTargetAdmissionMode('strict')
    setBatchAdmissionTargetIds([])
    setBatchAdmissionReason('')
    setCorrectionTargetId('')
    setCorrectionReason('')
    setTargetSearch('')
    setManualTargetSearch('')
    setQualityAssessments({})
    setQualityReasons({})
    setQualityDimensions({})
    setAlternativeReviews({})
    setAuthoringDocument(null)
    authoringDocumentRequest.current = null
    authoringDocumentRequestToken.current += 1
    setDocumentEvidenceIds([])
    setDocumentHighlightGroups([])
    setDocumentOpen(false)
    setDocumentLoading(false)
    setDocumentError('')
    let cancelled = false
    const jobRequests = Promise.allSettled([
      api.authoringGenerationJobs(datasetId),
      api.authoringDiscoveryJobs(datasetId),
      api.authoringAnalysisJobs(datasetId),
      api.authoringQualityJobs(datasetId),
    ])
    void (async () => {
      const coreResults = await Promise.allSettled([
        api.authoringTargets(datasetId),
        api.authoringCandidates(datasetId),
      ])
      if (cancelled) return
      const [targetResult, candidateResult] = coreResults
      const nextTargets = targetResult.status === 'fulfilled' ? targetResult.value : cached?.targets ?? []
      const nextCandidates = candidateResult.status === 'fulfilled' ? candidateResult.value : cached?.candidates ?? []
      authoringWorkspaceSnapshots.set(datasetId, { targets: nextTargets, candidates: nextCandidates })
      setTargets(nextTargets)
      setCandidates(nextCandidates)
      setWorkspaceLoading(false)

      const failures = coreResults
        .filter((result): result is PromiseRejectedResult => result.status === 'rejected')
        .map((result) => result.reason instanceof Error ? result.reason.message : String(result.reason))
      if (failures.length) setError(failures.join(' · '))

      const [generationResult, discoveryResult, analysisResult, qualityResult] = await jobRequests
      if (cancelled) return
      if (generationResult.status === 'fulfilled') setGenerationJob(visibleGenerationJob(generationResult.value))
      if (discoveryResult.status === 'fulfilled') setDiscoveryJob(visibleDiscoveryJob(discoveryResult.value))
      if (analysisResult.status === 'fulfilled') setAnalysisJob(analysisResult.value.find((job) => ['queued', 'running'].includes(job.state)) ?? analysisResult.value[0] ?? null)
      if (qualityResult.status === 'fulfilled') setQualityJob(qualityResult.value.find((job) => ['queued', 'running'].includes(job.state)) ?? qualityResult.value[0] ?? null)
      const jobFailures = [generationResult, discoveryResult, analysisResult, qualityResult]
        .filter((result): result is PromiseRejectedResult => result.status === 'rejected')
        .map((result) => result.reason instanceof Error ? result.reason.message : String(result.reason))
      if (jobFailures.length) setError([...failures, ...jobFailures].join(' · '))
    })().catch((cause) => {
      if (!cancelled) {
        setWorkspaceLoading(false)
        setError(cause instanceof Error ? cause.message : String(cause))
      }
    })
    return () => { cancelled = true }
  }, [initialDataset?.authoring_dataset_id])
  useEffect(() => {
    if (!dataset || workspaceLoading) return
    authoringWorkspaceSnapshots.set(dataset.authoring_dataset_id, { targets, candidates })
  }, [candidates, dataset?.authoring_dataset_id, targets, workspaceLoading])
  useEffect(() => {
    if (generationCapability !== 'all' && !generationCategories.includes(generationCapability)) {
      setGenerationCapability('all')
    }
  }, [generationCapability, generationCategories])
  useEffect(() => {
    const nextId = manualTarget?.target_id ?? ''
    if (nextId !== manualTargetId) setManualTargetId(nextId)
  }, [manualTarget?.target_id, manualTargetId])
  useEffect(() => {
    const nextId = admissionTarget?.target_id ?? ''
    if (nextId !== admissionTargetId) setAdmissionTargetId(nextId)
  }, [admissionTarget?.target_id, admissionTargetId])
  useEffect(() => {
    if (generationLimit > 0) {
      setGenerationCount((current) => Math.min(Math.max(1, current), generationLimit))
    }
  }, [generationLimit])
  useEffect(() => {
    if (!message) return
    const timer = window.setTimeout(() => setMessage(''), 3600)
    return () => window.clearTimeout(timer)
  }, [message])
  const refreshCandidates = async (datasetId: string) => setCandidates(await api.authoringCandidates(datasetId))
  useEffect(() => {
    if (!analysisJobActive || !analysisJob?.started_at) { setAnalysisElapsedSeconds(0); return }
    const update = () => setAnalysisElapsedSeconds(Math.max(0, Math.floor((Date.now() - Date.parse(analysisJob.started_at!)) / 1000)))
    update()
    const timer = window.setInterval(update, 1000)
    return () => window.clearInterval(timer)
  }, [analysisJob?.job_id, analysisJob?.started_at, analysisJobActive])
  useEffect(() => {
    if (!dataset || !analysisJobActive) return
    let cancelled = false
    let inFlight = false
    const refresh = async () => {
      if (inFlight) return
      inFlight = true
      try {
        const jobs = await api.authoringAnalysisJobs(dataset.authoring_dataset_id)
        const next = jobs.find((job) => ['queued', 'running'].includes(job.state)) ?? jobs[0] ?? null
        if (cancelled) return
        setAnalysisJob(next)
        if (next?.state === 'completed') {
          setMessage(t('product.authoring.analyzed'))
        }
      } catch (cause) {
        if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause))
      } finally {
        inFlight = false
      }
    }
    const timer = window.setInterval(() => { void refresh() }, 1000)
    return () => { cancelled = true; window.clearInterval(timer) }
  }, [analysisJob?.job_id, analysisJob?.state, analysisJobActive, dataset?.authoring_dataset_id, onChanged, t])
  useEffect(() => {
    if (!dataset || analysisJob?.state !== 'completed' || !['uploaded', 'interrupted', 'failed'].includes(dataset.state)) return
    let cancelled = false
    let timer = 0
    const reconcile = async () => {
      try {
        const updated = await api.authoringDataset(dataset.authoring_dataset_id)
        if (cancelled) return
        if (['uploaded', 'interrupted', 'failed'].includes(updated.state)) {
          timer = window.setTimeout(() => { void reconcile() }, 2500)
          return
        }
        setDataset(updated)
        setError('')
        setMessage(t('product.authoring.analyzed'))
        await onChanged?.()
      } catch {
        if (!cancelled) timer = window.setTimeout(() => { void reconcile() }, 2500)
      }
    }
    void reconcile()
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [analysisJob?.job_id, analysisJob?.state, dataset?.authoring_dataset_id, dataset?.state, onChanged, t])
  useEffect(() => {
    if (!dataset || !generationJob || !['queued', 'running'].includes(generationJob.state)) return
    let cancelled = false
    let inFlight = false
    const refresh = async () => {
      if (inFlight) return
      inFlight = true
      try {
        const next = await refreshGenerationJobs(dataset.authoring_dataset_id)
        if (!next || !['queued', 'running'].includes(next.state)) {
          await refreshCandidates(dataset.authoring_dataset_id)
          await onChanged?.()
        }
      } catch (cause) {
        if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause))
      } finally {
        inFlight = false
      }
    }
    const timer = window.setInterval(() => { void refresh() }, 850)
    return () => { cancelled = true; window.clearInterval(timer) }
  }, [dataset?.authoring_dataset_id, generationJob?.job_id, generationJob?.state, onChanged, refreshGenerationJobs])
  useEffect(() => {
    if (!dataset || !qualityJobActive) return
    let cancelled = false
    let inFlight = false
    const refresh = async () => {
      if (inFlight) return
      inFlight = true
      try {
        const jobs = await api.authoringQualityJobs(dataset.authoring_dataset_id)
        const next = jobs.find((job) => ['queued', 'running'].includes(job.state)) ?? jobs[0] ?? null
        if (cancelled) return
        setQualityJob(next)
        if (next && !['queued', 'running'].includes(next.state)) {
          const completed = next.items.filter((item) => item.assessment_id).map((item) => item.candidate_id)
          const updates = await Promise.all(completed.map(async (candidateId) => [candidateId, await api.authoringCandidateQualityAssessments(dataset.authoring_dataset_id, candidateId)] as const))
          if (!cancelled) setQualityAssessments((current) => ({ ...current, ...Object.fromEntries(updates) }))
        }
      } catch (cause) {
        if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause))
      } finally {
        inFlight = false
      }
    }
    const timer = window.setInterval(() => { void refresh() }, 1000)
    return () => { cancelled = true; window.clearInterval(timer) }
  }, [dataset?.authoring_dataset_id, qualityJob?.job_id, qualityJob?.state, qualityJobActive])
  useEffect(() => {
    if (!discoveryJobActive || !discoveryJob?.started_at) {
      setDiscoveryElapsedSeconds(0)
      return
    }
    const update = () => setDiscoveryElapsedSeconds(Math.max(0, Math.floor((Date.now() - Date.parse(discoveryJob.started_at!)) / 1000)))
    update()
    const timer = window.setInterval(update, 1000)
    return () => window.clearInterval(timer)
  }, [discoveryJob?.job_id, discoveryJob?.started_at, discoveryJobActive])
  useEffect(() => {
    if (!dataset || !discoveryJob || !['queued', 'running'].includes(discoveryJob.state)) return
    let cancelled = false
    let inFlight = false
    const refresh = async () => {
      if (inFlight) return
      inFlight = true
      try {
        const next = await refreshDiscoveryJobs(dataset.authoring_dataset_id)
        if (!next) return
        if (['queued', 'running'].includes(next.state)) {
          // Rule discovery has already covered the full document. Once that
          // first snapshot is saved, let authors use it while the optional
          // model suggestion continues in the background.
          if (next.rule_target_count > 0 && targets.length === 0) {
            const [nextTargets, datasets] = await Promise.all([
              api.authoringTargets(dataset.authoring_dataset_id),
              api.authoringDatasets(),
            ])
            if (cancelled) return
            setTargets(nextTargets)
            setDataset(datasets.find((item) => item.authoring_dataset_id === dataset.authoring_dataset_id) ?? dataset)
          }
          return
        }
        if (next.state === 'completed') {
          const [nextTargets, datasets] = await Promise.all([
            api.authoringTargets(dataset.authoring_dataset_id),
            api.authoringDatasets(),
          ])
          if (cancelled) return
          setTargets(nextTargets)
          setDataset(datasets.find((item) => item.authoring_dataset_id === dataset.authoring_dataset_id) ?? dataset)
          setMessage(t('product.authoring.targetsReady'))
          await onChanged?.()
        }
      } catch (cause) {
        if (!cancelled) setError(cause instanceof Error ? cause.message : String(cause))
      } finally {
        inFlight = false
      }
    }
    void refresh()
    const timer = window.setInterval(() => { void refresh() }, 850)
    return () => { cancelled = true; window.clearInterval(timer) }
  }, [dataset?.authoring_dataset_id, discoveryJob?.job_id, discoveryJob?.state, onChanged, refreshDiscoveryJobs, t, targets.length])
  const upload = async (file: File | undefined) => {
    if (!file) return
    if (dataset && (hasUnsavedChanges || anyAuthoringJobActive) && !window.confirm(t('product.authoring.replaceDocxConfirm'))) return
    setBusy(true); setError('')
    try { const value = await api.uploadAuthoringDocument(file); authoringWorkspaceSnapshots.delete(value.authoring_dataset_id); setDataset(value); setReleaseName(defaultAuthoringReleaseName(value.source.original_filename)); setReleaseVersion('1.0.0'); setTargets([]); setCandidates([]); setAnalysisJob(null); setGenerationJob(null); setDiscoveryJob(null); setQualityJob(null); setWorkspaceLoading(false); setTargetPreviews({}); setExpandedSourceIds({}); setAnswerDrafts({}); setResolutionEdits({}); setEdits({}); setAnswerEdits({}); setQualityAssessments({}); setTargetAdmissionMode('strict'); setBatchAdmissionTargetIds([]); setBatchAdmissionReason(''); setCorrectionTargetId(''); setCorrectionReason(''); setAuthoringDocument(null); authoringDocumentRequest.current = null; authoringDocumentRequestToken.current += 1; setDocumentEvidenceIds([]); setDocumentOpen(false); setDocumentLoading(false); setDocumentError(''); setMessage(t('product.authoring.uploaded')); await onChanged?.() }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const handleUploadInput = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.currentTarget.files?.[0]
    event.currentTarget.value = ''
    void upload(file)
  }
  const analyze = async () => {
    if (!dataset) return
    setBusy(true); setError('')
    try {
      let job: AuthoringAnalysisJob
      try {
        job = await api.createAuthoringAnalysisJob(dataset.authoring_dataset_id)
      } catch (cause) {
        const active = (await api.authoringAnalysisJobs(dataset.authoring_dataset_id)).find((item) => ['queued', 'running'].includes(item.state))
        if (!active) throw cause
        job = active
      }
      setAnalysisJob(job)
      onJobsObserved?.(dataset.authoring_dataset_id, { analysis: [job] })
      setTargets([])
      setCandidates([])
      setDiscoveryJob(null)
      setQualityJob(null)
      setTargetPreviews({})
      setExpandedSourceIds({})
      setAnswerDrafts({})
      setAuthoringDocument(null)
      authoringDocumentRequest.current = null
      authoringDocumentRequestToken.current += 1
      setDocumentEvidenceIds([])
      setDocumentOpen(false)
      setDocumentLoading(false)
      setDocumentError('')
      setMessage(t('product.authoring.analysisQueued'))
      await onChanged?.()
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const cancelAnalysis = async () => {
    if (!dataset || !analysisJob || !analysisJobActive) return
    setBusy(true); setError('')
    try { const job = await api.cancelAuthoringAnalysisJob(dataset.authoring_dataset_id, analysisJob.job_id); setAnalysisJob(job); onJobsObserved?.(dataset.authoring_dataset_id, { analysis: [job] }); setMessage(t('product.authoring.analysisCancelRequested')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const retryAnalysis = async () => {
    if (!dataset || !analysisJob || analysisJobActive) return
    setBusy(true); setError('')
    try { const job = await api.retryAuthoringAnalysisJob(dataset.authoring_dataset_id, analysisJob.job_id); setAnalysisJob(job); onJobsObserved?.(dataset.authoring_dataset_id, { analysis: [job] }); setMessage(t('product.authoring.analysisRetryQueued')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const discover = async (provider: 'rule' | 'ollama' | 'remote' = 'rule') => {
    if (!dataset) return
    const effectiveProvider = provider === 'rule' ? 'rule' : authoringModelProvider
    const authorization = effectiveProvider === 'rule' ? { remoteConsent: false } : authorizeModelAction(effectiveProvider)
    if (!authorization) return
    setBusy(true); setError('')
    try {
      let job: AuthoringDiscoveryJob
      try {
        job = await api.createAuthoringDiscoveryJob(dataset.authoring_dataset_id, effectiveProvider, authorization.remoteConsent)
      } catch (cause) {
        const active = visibleDiscoveryJob(await api.authoringDiscoveryJobs(dataset.authoring_dataset_id))
        if (!active || !['queued', 'running'].includes(active.state)) throw cause
        job = active
      }
      setDiscoveryJob(job)
      onJobsObserved?.(dataset.authoring_dataset_id, { discovery: [job] })
      setMessage(t('product.authoring.discoveryQueued'))
      await onChanged?.()
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const cancelDiscovery = async () => {
    if (!dataset || !discoveryJob || !discoveryJobActive) return
    setBusy(true); setError('')
    try { const job = await api.cancelAuthoringDiscoveryJob(dataset.authoring_dataset_id, discoveryJob.job_id); setDiscoveryJob(job); onJobsObserved?.(dataset.authoring_dataset_id, { discovery: [job] }); setMessage(t('product.authoring.discoveryCancelRequested')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const retryDiscovery = async () => {
    if (!dataset || !discoveryJob || discoveryJobActive) return
    const authorization = discoveryJob.provider === 'remote' ? authorizeModelAction('remote') : { remoteConsent: false }
    if (!authorization) return
    setBusy(true); setError('')
    try {
      const job = await api.retryAuthoringDiscoveryJob(dataset.authoring_dataset_id, discoveryJob.job_id, authorization.remoteConsent)
      setDiscoveryJob(job)
      onJobsObserved?.(dataset.authoring_dataset_id, { discovery: [job] })
      setMessage(t('product.authoring.discoveryRetryQueued'))
      await onChanged?.()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  useEffect(() => {
    // The reading view is intentionally fetched after the authoring controls
    // have painted. It stays cached locally, so opening a source passage is
    // immediate in the usual review path.
    if (!dataset || targets.length === 0 || authoringDocument) return
    const datasetId = dataset.authoring_dataset_id
    let cancelled = false
    const timer = window.setTimeout(() => {
      void fetchAuthoringDocument(datasetId)
        .then((view) => { if (!cancelled) setAuthoringDocument(view) })
        .catch(() => undefined)
    }, 280)
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [authoringDocument, dataset?.authoring_dataset_id, fetchAuthoringDocument, targets.length])
  const selectableTargets = () => {
    const groups = new Map<string, AuthoringTarget[]>()
    generationPool
      .forEach((target) => {
        const category = targetCategory(target.capability)
        groups.set(category, [...(groups.get(category) ?? []), target])
      })
    const selected: AuthoringTarget[] = []
    while (selected.length < requestedGenerationCount) {
      let added = false
      for (const group of groups.values()) {
        const target = group.shift()
        if (!target) continue
        selected.push(target)
        added = true
        if (selected.length === requestedGenerationCount) break
      }
      if (!added) break
    }
    return selected
  }
  const generateBatch = async () => {
    if (!dataset) return
    const selected = selectableTargets()
    if (!selected.length) { setMessage(t('product.authoring.noTargetsForSelection')); return }
    const authorization = authorizeModelAction(authoringModelProvider)
    if (!authorization) return
    setBusy(true); setError('')
    try {
      const job = await api.createAuthoringGenerationJob(dataset.authoring_dataset_id, selected.map((target) => target.target_id), authoringModelProvider, authorization.remoteConsent)
      setGenerationJob(job)
      onJobsObserved?.(dataset.authoring_dataset_id, { generation: [job] })
      setMessage(t('product.authoring.batchQueued', { count: selected.length }))
      await onChanged?.()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const cancelGenerationBatch = async () => {
    if (!dataset || !generationJob || !generationJobActive) return
    setBusy(true); setError('')
    try {
      const job = await api.cancelAuthoringGenerationJob(dataset.authoring_dataset_id, generationJob.job_id)
      setGenerationJob(job)
      onJobsObserved?.(dataset.authoring_dataset_id, { generation: [job] })
      setMessage(t('product.authoring.batchCancellationRequested'))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const retryGenerationBatch = async () => {
    if (!dataset || !generationJob || generationJobActive) return
    const authorization = generationJob.provider === 'remote' ? authorizeModelAction('remote') : { remoteConsent: false }
    if (!authorization) return
    setBusy(true); setError('')
    try {
      const job = await api.retryAuthoringGenerationJob(dataset.authoring_dataset_id, generationJob.job_id, undefined, authorization.remoteConsent)
      setGenerationJob(job)
      onJobsObserved?.(dataset.authoring_dataset_id, { generation: [job] })
      setMessage(t('product.authoring.batchRetryQueued'))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const reviewTargetAdmission = async (target: AuthoringTarget, decision: 'PASS' | 'FAIL') => {
    const reason = admissionReasons[target.target_id]?.trim()
    if (!dataset || !reviewer.trim() || !reason) return
    setBusy(true); setError('')
    try {
      const updated = await api.reviewAuthoringTargetAdmission(dataset.authoring_dataset_id, target.target_id, decision, reviewer, reason)
      setTargets((current) => current.map((item) => item.target_id === target.target_id ? updated : item))
      setAdmissionReasons((current) => ({ ...current, [target.target_id]: '' }))
      setMessage(decision === 'PASS' ? t('product.authoring.targetAdmitted') : t('product.authoring.targetRejected'))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const batchAdmitTargets = async () => {
    if (!dataset || targetAdmissionMode !== 'advanced' || !reviewer.trim() || !batchAdmissionReason.trim() || !batchAdmissionTargetIds.length) return
    setBusy(true); setError('')
    try {
      const value = await api.batchAdmitAuthoringTargets(dataset.authoring_dataset_id, batchAdmissionTargetIds, reviewer, batchAdmissionReason)
      const replacements = new Map(value.targets.map((target) => [target.target_id, target]))
      setTargets((current) => current.map((target) => replacements.get(target.target_id) ?? target))
      setBatchAdmissionTargetIds([])
      setBatchAdmissionReason('')
      setMessage(t('product.authoring.batchTargetsAdmitted', { count: value.targets.length }))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const createTargetCorrection = async () => {
    if (!dataset || !correctionTarget || !reviewer.trim() || !correctionReason.trim()) return
    setBusy(true); setError('')
    try {
      const value = await api.createAuthoringTargetRevision(dataset.authoring_dataset_id, correctionTarget.target_id, reviewer, correctionReason)
      setTargets((current) => [
        ...current.map((target) => target.target_id === value.superseded.target_id ? value.superseded : target),
        value.successor,
      ])
      setCorrectionTargetId('')
      setCorrectionReason('')
      setAdmissionTargetId(value.successor.target_id)
      setMessage(t('product.authoring.targetRevisionCreated', { revision: value.successor.revision_number ?? 1 }))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const reassessTargets = async () => {
    if (!dataset) return
    setBusy(true); setError('')
    try { const value = await api.reassessAuthoringTargets(dataset.authoring_dataset_id); setTargets(value.targets); setReassessmentSummary(value.summary); setMessage(t('product.authoring.targetsReassessed', { count: value.targets.length })) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const loadQualityAssessments = async (candidate: AuthoringCandidate) => {
    if (!dataset || qualityLoadingIds[candidate.candidate_id]) return
    setQualityLoadingIds((current) => ({ ...current, [candidate.candidate_id]: true })); setError('')
    try {
      const assessments = await api.authoringCandidateQualityAssessments(dataset.authoring_dataset_id, candidate.candidate_id)
      setQualityAssessments((current) => ({ ...current, [candidate.candidate_id]: assessments }))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setQualityLoadingIds((current) => ({ ...current, [candidate.candidate_id]: false })) }
  }
  const refreshStructuralQualityAssessment = async (candidate: AuthoringCandidate) => {
    if (!dataset || qualityLoadingIds[candidate.candidate_id]) return
    setQualityLoadingIds((current) => ({ ...current, [candidate.candidate_id]: true })); setError('')
    try {
      const assessment = await api.refreshAuthoringCandidateStructuralQualityAssessment(dataset.authoring_dataset_id, candidate.candidate_id)
      setQualityAssessments((current) => ({
        ...current,
        [candidate.candidate_id]: [assessment, ...(current[candidate.candidate_id] ?? []).filter((item) => item.assessment_id !== assessment.assessment_id)],
      }))
      setMessage(t('product.authoring.structuralQualityRefreshed', { count: assessment.alternative_candidates.length }))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setQualityLoadingIds((current) => ({ ...current, [candidate.candidate_id]: false })) }
  }
  const createQualityAssessmentJob = async () => {
    if (!dataset) return
    const ids = candidates.filter((candidate) => candidate.state === 'review_required' && candidate.answer_evidence && !candidate.gates.some((gate) => gate.status === 'FAIL')).map((candidate) => candidate.candidate_id)
    if (!ids.length) { setMessage(t('product.authoring.noQualityCandidates')); return }
    const authorization = authorizeModelAction(authoringModelProvider)
    if (!authorization) return
    setBusy(true); setError('')
    try { const job = await api.createAuthoringQualityJob(dataset.authoring_dataset_id, ids, authoringModelProvider, authorization.remoteConsent); setQualityJob(job); onJobsObserved?.(dataset.authoring_dataset_id, { quality: [job] }); setMessage(t('product.authoring.qualityQueued', { count: ids.length })) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const cancelQualityAssessmentJob = async () => {
    if (!dataset || !qualityJob || !qualityJobActive) return
    setBusy(true); setError('')
    try { const job = await api.cancelAuthoringQualityJob(dataset.authoring_dataset_id, qualityJob.job_id); setQualityJob(job); onJobsObserved?.(dataset.authoring_dataset_id, { quality: [job] }); setMessage(t('product.authoring.qualityCancelRequested')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const retryQualityAssessmentJob = async () => {
    if (!dataset || !qualityJob || qualityJobActive) return
    const authorization = qualityJob.provider === 'remote' ? authorizeModelAction('remote') : { remoteConsent: false }
    if (!authorization) return
    setBusy(true); setError('')
    try { const job = await api.retryAuthoringQualityJob(dataset.authoring_dataset_id, qualityJob.job_id, undefined, authorization.remoteConsent); setQualityJob(job); onJobsObserved?.(dataset.authoring_dataset_id, { quality: [job] }); setMessage(t('product.authoring.qualityRetryQueued')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const currentQualityAssessment = (candidateId: string) => [...(qualityAssessments[candidateId] ?? [])].filter((assessment) => !assessment.stale).sort((left, right) => right.created_at.localeCompare(left.created_at))[0] ?? null
  const currentResolution = (candidate: AuthoringCandidate): AuthoringResolution | null => resolutionEdits[candidate.candidate_id] ?? candidate.answer_evidence
  const updateResolution = (candidate: AuthoringCandidate, patch: Partial<AuthoringResolution>) => {
    const resolution = currentResolution(candidate)
    if (!resolution) return
    setResolutionEdits((current) => ({ ...current, [candidate.candidate_id]: { ...resolution, ...patch } }))
  }
  const changeAnswerKind = (candidate: AuthoringCandidate, answerKind: AuthoringResolution['answer_kind']) => {
    const resolution = currentResolution(candidate)
    if (!resolution) return
    const updated = resolutionForAnswerKind(resolution, answerKind)
    setResolutionEdits((current) => ({ ...current, [candidate.candidate_id]: updated }))
    setAnswerEdits((current) => ({ ...current, [candidate.candidate_id]: canonicalAnswerEditorText(updated) }))
  }
  const addAlternativeToGold = (candidate: AuthoringCandidate, objectId: string) => {
    const resolution = currentResolution(candidate)
    if (!resolution) return
    const evidence = resolution.evidence ?? []
    if (evidence.some((item) => item.source_object_id === objectId)) return
    const required_group = evidence[0]?.required_group || 'group-1'
    updateResolution(candidate, { evidence: [...evidence, { source_object_id: objectId, required_group, near_miss_object_ids: [] }] })
  }
  const loadTargetPreview = async (targetId: string) => {
    if (!dataset || targetPreviews[targetId] || previewLoadingIds[targetId]) return
    setPreviewLoadingIds((current) => ({ ...current, [targetId]: true }))
    try {
      const preview = await api.authoringTargetPreview(dataset.authoring_dataset_id, targetId)
      setTargetPreviews((current) => ({ ...current, [targetId]: preview }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setPreviewLoadingIds((current) => ({ ...current, [targetId]: false }))
    }
  }
  const toggleTargetPreview = (targetId: string) => {
    const willOpen = !expandedSourceIds[targetId]
    setExpandedSourceIds((current) => ({ ...current, [targetId]: willOpen }))
    if (willOpen) void loadTargetPreview(targetId)
  }
  const preloadGroupPreviews = (groupTargets: AuthoringTarget[]) => {
    // A collapsed category should stay inexpensive.  Once a person opens it,
    // preload only the visible source rows so their actual document excerpts
    // replace generic labels without making the author wait for every target.
    groupTargets.slice(0, 6).forEach((target) => void loadTargetPreview(target.target_id))
  }
  const generateAnswer = async (candidate: AuthoringCandidate) => {
    if (!dataset) return
    const authorization = authorizeModelAction(authoringModelProvider)
    if (!authorization) return
    setBusy(true); setError('')
    try {
      const resolved = await api.generateAuthoringAnswer(dataset.authoring_dataset_id, candidate.candidate_id, candidate.version, authoringModelProvider, authorization.remoteConsent)
      setCandidates((current) => current.map((item) => item.candidate_id === candidate.candidate_id ? resolved : item))
      setMessage(t('product.authoring.answerProposalReady'))
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const resolveManual = async (candidate: AuthoringCandidate) => {
    const draft = answerDrafts[candidate.candidate_id]?.trim()
    if (!dataset || !draft) return
    setBusy(true); setError('')
    try { const primaryIds = targetById.get(candidate.target_id)?.primary_object_ids ?? []; const resolved = await api.resolveAuthoringCandidate(dataset.authoring_dataset_id, candidate.candidate_id, candidate.version, { answer_kind: 'text', canonical_answer: draft, evidence: primaryIds.map((source_object_id) => ({ source_object_id, required_group: 'group-1' })) }); setCandidates((current) => current.map((item) => item.candidate_id === candidate.candidate_id ? resolved : item)); setAnswerDrafts((current) => ({ ...current, [candidate.candidate_id]: '' })); setMessage(t('product.authoring.answerProposalReady')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const createManual = async (target: AuthoringTarget) => {
    if (!dataset || !manualQuestion.trim()) return
    setBusy(true); setError('')
    try { let candidate = await api.createAuthoringQuestion(dataset.authoring_dataset_id, target.target_id, manualQuestion.trim()); if (manualCandidateAnswer.trim()) candidate = await api.resolveAuthoringCandidate(dataset.authoring_dataset_id, candidate.candidate_id, candidate.version, { answer_kind: 'text', canonical_answer: manualCandidateAnswer.trim(), evidence: target.primary_object_ids.map((source_object_id) => ({ source_object_id, required_group: 'group-1' })) }); setCandidates((current) => [...current, candidate]); setManualQuestion(''); setManualCandidateAnswer(''); setMessage(t('product.authoring.questionProposalReady')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const review = async (candidate: AuthoringCandidate, decision: 'accept' | 'reject') => {
    if (!dataset || !canSubmitAuthoringReview(dataset.authoring_dataset_id, reviewer)) return
    setBusy(true); setError('')
    try {
      const qualityDecision = decision === 'accept'
        ? buildHumanVerifiedDecision(
          qualityReasons[candidate.candidate_id] ?? '',
          currentQualityAssessment(candidate.candidate_id)?.alternative_candidates ?? [],
          alternativeReviews[candidate.candidate_id] ?? {},
          requiredQualityDimensions.filter((dimension) => qualityDimensions[candidate.candidate_id]?.[dimension]),
        )
        : undefined
      await api.reviewAuthoringCandidate(dataset.authoring_dataset_id, candidate.candidate_id, candidate.version, decision, reviewer, '', undefined, undefined, qualityDecision)
      await refreshCandidates(dataset.authoring_dataset_id)
      setEdits((current) => { const next = { ...current }; delete next[candidate.candidate_id]; return next })
      setAnswerEdits((current) => { const next = { ...current }; delete next[candidate.candidate_id]; return next })
      setResolutionEdits((current) => { const next = { ...current }; delete next[candidate.candidate_id]; return next })
      setQualityReasons((current) => ({ ...current, [candidate.candidate_id]: '' }))
      setQualityDimensions((current) => ({ ...current, [candidate.candidate_id]: {} }))
      setAlternativeReviews((current) => { const next = { ...current }; delete next[candidate.candidate_id]; return next })
      setMessage(decision === 'accept' ? t('product.authoring.candidateApproved') : t('product.authoring.candidateRejected'))
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const edit = async (candidate: AuthoringCandidate) => {
    if (!dataset || !reviewer.trim()) return
    const editedQuestion = edits[candidate.candidate_id]?.trim()
    const editedAnswer = answerEdits[candidate.candidate_id]
    const originalAnswer = canonicalAnswerEditorText(candidate.answer_evidence)
    const questionChanged = Boolean(editedQuestion && editedQuestion !== candidate.question)
    const answerChanged = Boolean(candidate.answer_evidence && editedAnswer !== undefined && editedAnswer !== originalAnswer)
    const structuredResolution = resolutionEdits[candidate.candidate_id]
    const resolutionBase = structuredResolution ?? candidate.answer_evidence
    const editedResolution = resolutionBase && (structuredResolution || answerChanged)
      ? resolutionWithEditedCanonical(
        resolutionBase,
        editedAnswer ?? canonicalAnswerEditorText(resolutionBase),
      )
      : undefined
    if (!questionChanged && !editedResolution) return
    setBusy(true); setError('')
    try { await api.reviewAuthoringCandidate(dataset.authoring_dataset_id, candidate.candidate_id, candidate.version, 'edit', reviewer, '', questionChanged ? editedQuestion : undefined, editedResolution); await refreshCandidates(dataset.authoring_dataset_id); setEdits((current) => { const next = { ...current }; delete next[candidate.candidate_id]; return next }); setResolutionEdits((current) => { const next = { ...current }; delete next[candidate.candidate_id]; return next }); setAnswerEdits((current) => { const next = { ...current }; delete next[candidate.candidate_id]; return next }); setQualityAssessments((current) => ({ ...current, [candidate.candidate_id]: [] })); setMessage(t('product.authoring.editSaved')) }
    catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
    finally { setBusy(false) }
  }
  const openAuthoringDocument = async (highlightGroups: EvidenceHighlightGroup[]) => {
    if (!dataset) return
    const evidenceIds = [...new Set(highlightGroups.flatMap((group) => group.objectIds))]
    setDocumentEvidenceIds(evidenceIds)
    setDocumentHighlightGroups(highlightGroups)
    setDocumentOpen(true)
    setDocumentError('')
    if (authoringDocument) return
    const token = authoringDocumentRequestToken.current + 1
    authoringDocumentRequestToken.current = token
    const request = fetchAuthoringDocument(dataset.authoring_dataset_id)
    setDocumentLoading(true)
    await yieldToBrowserPaint()
    try {
      const view = await request
      if (authoringDocumentRequestToken.current === token) setAuthoringDocument(view)
    } catch (cause) {
      if (authoringDocumentRequestToken.current === token) setDocumentError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      if (authoringDocumentRequestToken.current === token) setDocumentLoading(false)
    }
  }
  const closeAuthoringDocument = () => {
    authoringDocumentRequestToken.current += 1
    setDocumentOpen(false)
    setDocumentEvidenceIds([])
    setDocumentHighlightGroups([])
    setDocumentLoading(false)
    setDocumentError('')
  }
  const publishFormalRelease = async () => {
    if (!dataset || !reviewer.trim()) return
    setBusy(true); setError('')
    try {
      if (anyAuthoringJobActive) return
      await api.publishAuthoringFormalRelease(dataset.authoring_dataset_id, releaseName, releaseVersion, localReleaseManager)
      setMessage(t('product.authoring.published'))
      await onRegistered()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setBusy(false)
    }
  }
  const sourceSummary = (target: AuthoringTarget) => {
    const preview = targetPreviews[target.target_id]
    const source = preview?.source.find((item) => item.text.trim()) ?? preview?.source[0]
    if (!source) return { title: targetLocation(target), subtitle: t('product.authoring.verifiedSource') }
    const text = source.text.trim()
    const headerPath = source.table?.header_path.filter(Boolean) ?? []
    return {
      title: headerPath.length ? [headerPath.join(' / '), text].filter(Boolean).join(' · ') : text || targetLocation(target),
      subtitle: source.table ? t('product.authoring.sourceTableCell') : source.object_type === 'block' || source.object_type === 'text_span' ? t('product.authoring.sourceParagraph') : t('product.authoring.sourceExcerpt'),
    }
  }
  const sourceHighlightsForCandidate = (candidate: AuthoringCandidate): EvidenceHighlightGroup[] => {
    const target = targetById.get(candidate.target_id)
    const resolution = currentResolution(candidate)
    const evidence = resolution?.evidence ?? []
    const requiredGroups = new Map<string, string[]>()
    evidence.forEach((item) => requiredGroups.set(item.required_group || 'group-1', [...(requiredGroups.get(item.required_group || 'group-1') ?? []), item.source_object_id]))
    const result: EvidenceHighlightGroup[] = [...requiredGroups.entries()].map(([group, objectIds]) => ({ id: `required-${group}`, label: t('product.authoring.evidenceRequiredGroup', { group }), tone: 'required', objectIds }))
    const nearMissIds = [...new Set(evidence.flatMap((item) => item.near_miss_object_ids ?? []))]
    if (target?.context_object_ids.length) result.push({ id: 'target-context', label: t('product.authoring.evidenceContext'), tone: 'context', objectIds: target.context_object_ids })
    if (nearMissIds.length) result.push({ id: 'near-miss', label: t('product.authoring.evidenceNearMiss'), tone: 'near-miss', objectIds: nearMissIds })
    if (resolution?.negative_scope_object_ids?.length) result.push({ id: 'negative', label: t('product.authoring.evidenceNegative'), tone: 'negative', objectIds: resolution.negative_scope_object_ids })
    if (!result.length) result.push({ id: 'candidate-source', label: t('product.authoring.evidenceCandidateSource'), tone: 'required', objectIds: candidate.source_object_ids })
    return result
  }
  const sourceHighlightsForTarget = (target: AuthoringTarget): EvidenceHighlightGroup[] => {
    const result: EvidenceHighlightGroup[] = []
    if (target.primary_object_ids.length) result.push({ id: 'target-primary', label: t('product.authoring.evidenceRequiredGroup', { group: '1' }), tone: 'required', objectIds: target.primary_object_ids })
    if (target.context_object_ids.length) result.push({ id: 'target-context', label: t('product.authoring.evidenceContext'), tone: 'context', objectIds: target.context_object_ids })
    return result
  }
  const needsAnalysis = Boolean(dataset && ['uploaded', 'interrupted', 'failed'].includes(dataset.state))
  const analysisAwaitingDataset = Boolean(needsAnalysis && analysisJob?.state === 'completed')
  const needsDiscovery = Boolean(dataset && dataset.state === 'analyzed' && !discoveryJob)
  const admittedCount = currentTargets.filter((target) => target.admission_state === 'ADMITTED').length
  const rejectedCount = currentTargets.filter((target) => target.admission_state === 'REJECTED').length
  const legacyTargetCount = targets.filter((target) => target.migration_required || !target.primary_object_ids.length || !target.target_revision_digest).length
  const analysisProgress = analysisJob?.progress_percent ?? (analysisJob?.total_records && analysisJob.processed_records !== undefined ? Math.round(analysisJob.processed_records / analysisJob.total_records * 100) : null)
  const hasApprovedCandidate = candidates.some((candidate) => candidate.state === 'approved')
  if (documentOpen) {
    return <div className="docx-authoring-panel docx-authoring-panel--reader">
      {authoringDocument && dataset && <FormalDocumentViewer view={authoringDocument} evidenceIds={documentEvidenceIds} highlightGroups={documentHighlightGroups} onBack={closeAuthoringDocument} sourceUrl={api.authoringSourceUrl(dataset.authoring_dataset_id)} nativeUrl={api.authoringNativeDocumentUrl(dataset.authoring_dataset_id)} />}
      {!authoringDocument && documentLoading && <div className="formal-loading"><span className="loading__bar" /><p>{t('product.datasets.loadingDocument')}</p></div>}
      {!authoringDocument && !documentLoading && documentError && <div className="formal-document-error"><ErrorBanner message={documentError} /><Button variant="quiet" onClick={closeAuthoringDocument}>{t('product.datasets.backToQuestions')}</Button></div>}
    </div>
  }
  return <div className="docx-authoring-panel">
    {!dataset && <section className="docx-upload-choice">
      <span className="docx-authoring-icon"><FileText size={19} /></span>
      <label className="docx-select-button"><Upload size={15} /><span>{busy ? t('product.authoring.working') : t('product.authoring.chooseDocx')}</span><input type="file" accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document" onChange={handleUploadInput} disabled={busy} /></label>
    </section>}
    {dataset && workspaceLoading && <section className="authoring-stage authoring-stage--working"><b>{dataset.source.original_filename}</b><span role="status">{t('product.authoring.working')}</span></section>}
    {dataset && !workspaceLoading && !needsAnalysis && <section className="model-source-control"><div><b>{t('product.authoring.modelSourceTitle')}</b><small>{authoringModelProvider === 'remote' ? t('product.authoring.remoteModelWarning') : t('product.authoring.localModelHint')}</small></div><SegmentedControl label={t('product.authoring.modelSourceTitle')} value={authoringModelProvider} onChange={setAuthoringModelProvider} options={[{ value: 'ollama', label: t('product.authoring.localModel') }, { value: 'remote', label: t('product.authoring.remoteModel') }]} /></section>}
    {dataset && !workspaceLoading && needsAnalysis && !analysisJobActive && !analysisAwaitingDataset && <section className="authoring-stage"><div><b>{dataset.source.original_filename}</b><small>{t('product.authoring.analysisNoModel')}</small></div><Button variant="primary" onClick={() => void analyze()} disabled={busy}>{busy ? t('product.authoring.working') : t('product.authoring.analyze')}</Button></section>}
    {analysisJob && <section className="analysis-job-panel" aria-live="polite">
      <header><div><b>{t('product.authoring.analysisJobTitle')}</b><span>{t(`product.authoring.analysisState.${analysisJob.state}` as MessageKey)}</span></div>{analysisProgress !== null && <strong>{analysisProgress}%</strong>}</header>
      <div className={`analysis-job-panel__track${analysisProgress === null && analysisJobActive ? ' analysis-job-panel__track--indeterminate' : ''}`}><i style={analysisProgress === null ? undefined : { width: `${analysisProgress}%` }} /></div>
      <p>{t(`product.authoring.analysisPhase.${analysisJob.phase}` as MessageKey)}</p>
      {analysisJob.phase_detail && <details className="job-technical-details"><summary>{t('product.authoring.technicalJobDetails')}</summary><code>{analysisJob.phase_detail}</code></details>}
      <div className="analysis-job-panel__meta">{analysisJobActive && <span>{t('product.authoring.analysisElapsed', { seconds: analysisJob.elapsed_seconds ?? analysisElapsedSeconds })}</span>}{analysisJob.processed_records !== undefined && <span>{t('product.authoring.analysisRecords', { count: analysisJob.processed_records })}</span>}{analysisAwaitingDataset && <span role="status">{t('product.authoring.analysisSyncing')}</span>}</div>
      {analysisJob.state === 'failed' && <div className="discovery-job-panel__failure"><b>{t('product.authoring.analysisFailed')}</b>{analysisJob.error_detail && <code>{analysisJob.error_detail}</code>}</div>}
      <div className="generation-job-panel__actions">{analysisJobActive && <Button variant="quiet" disabled={busy || analysisJob.cancel_requested} onClick={() => void cancelAnalysis()}>{t('product.authoring.cancelAnalysis')}</Button>}{['failed', 'cancelled'].includes(analysisJob.state) && <Button variant="primary" disabled={busy} onClick={() => void retryAnalysis()}><RefreshCw size={14} />{t('product.authoring.retryAnalysis')}</Button>}</div>
    </section>}
    {dataset && !workspaceLoading && !needsAnalysis && !analysisJobActive && <section className="source-discovery-controls"><header><div><b>{t('product.authoring.prepareSources')}</b><small>{needsDiscovery ? t('product.authoring.discoveryChooseMethod') : t('product.authoring.discoveryCanRefresh')}</small></div>{targets.length > 0 && <span>{t('product.authoring.discoveryTargetCount', { count: targets.length })}</span>}</header><div>{targets.length > 0 && <Button variant="quiet" disabled={busy || discoveryJobActive} onClick={() => void reassessTargets()}><ShieldCheck size={14} />{legacyTargetCount ? t('product.authoring.migrateTargets', { count: legacyTargetCount }) : t('product.authoring.reassessTargets')}</Button>}<Button variant="primary" disabled={busy || discoveryJobActive} onClick={() => void discover('rule')}><ListTree size={14} />{t('product.authoring.ruleDiscovery')}</Button><Button variant="quiet" disabled={busy || discoveryJobActive} onClick={() => void discover('ollama')}><Sparkles size={14} />{t('product.authoring.modelDiscovery')}</Button></div><p>{t('product.authoring.discoveryExplicitModel')}</p></section>}
    {discoveryJob && <section className="discovery-job-panel" aria-live="polite">
      <div className="discovery-job-panel__header"><b>{t('product.authoring.discoveryJobTitle')}</b><span>{t(`product.authoring.discoveryState.${discoveryJob.state}` as MessageKey)}</span></div>
      <p>{t(`product.authoring.discoveryPhase.${discoveryJob.phase}` as MessageKey)}</p>
      {discoveryJob.phase_detail && <details className="job-technical-details"><summary>{t('product.authoring.technicalJobDetails')}</summary><code>{discoveryJob.phase_detail}</code></details>}
      <ol className="discovery-job-panel__steps">
        {(['building_rule_targets', 'awaiting_model', 'saving_results'] as const).map((phase, index) => {
          const order = (['building_rule_targets', 'awaiting_model', 'saving_results'] as string[]).indexOf(discoveryJob.phase)
          const complete = discoveryJob.state === 'completed' || (order > index && discoveryJob.phase !== 'failed')
          const active = discoveryJob.phase === phase && discoveryJobActive
          return <li key={phase} className={complete ? 'is-complete' : active ? 'is-active' : ''}><span>{index + 1}</span>{t(`product.authoring.discoveryPhase.${phase}` as MessageKey)}</li>
        })}
      </ol>
      <div className="discovery-job-panel__meta">
        {discoveryJob.rule_target_count > 0 && <span>{t('product.authoring.discoveryRuleTargets', { count: discoveryJob.rule_target_count })}</span>}
        {discoveryJobActive && <span>{t('product.authoring.discoveryElapsed', { seconds: discoveryElapsedSeconds })}</span>}
        {discoveryJob.state === 'completed' && <span>{t('product.authoring.discoveryTargetCount', { count: discoveryJob.target_count })}</span>}
      </div>
      {discoveryJob.state === 'failed' && <div className="discovery-job-panel__failure"><b>{t('product.authoring.discoveryFailed')}</b><span>{t('product.authoring.discoveryRetryHint')}</span>{discoveryJob.error_detail && <details><summary>{t('product.authoring.discoveryTechnicalDetails')}</summary><code>{discoveryJob.error_detail}</code></details>}</div>}
      {['failed', 'cancelled'].includes(discoveryJob.state) && <div className="discovery-job-panel__actions"><Button variant="primary" disabled={busy} onClick={() => void retryDiscovery()}><RefreshCw size={14} />{t('product.authoring.retryDiscovery')}</Button></div>}
      {discoveryJobActive && <div className="discovery-job-panel__actions"><Button variant="quiet" disabled={busy || discoveryJob.cancel_requested} onClick={() => void cancelDiscovery()}>{t('product.authoring.cancelDiscovery')}</Button></div>}
    </section>}
    {reassessmentSummary && <section className="target-reassessment-summary" aria-live="polite"><header><b>{t('product.authoring.reassessmentSummary')}</b><span>{t('product.authoring.reassessmentTotal', { count: reassessmentSummary.target_count })}</span></header><div><span>{t('product.authoring.reassessmentMigrated', { count: reassessmentSummary.migrated_count })}</span><span>{t('product.authoring.reassessmentChecked', { count: reassessmentSummary.reassessed_count })}</span><span>{t('product.authoring.reassessmentAdmitted', { count: reassessmentSummary.admitted_count })}</span><span>{t('product.authoring.reassessmentPending', { count: reassessmentSummary.pending_count })}</span><span>{t('product.authoring.reassessmentRejected', { count: reassessmentSummary.rejected_count })}</span></div>{reassessmentSummary.pending_count > 0 && <p>{t('product.authoring.reassessmentPendingNext')}</p>}{reassessmentSummary.rejected_count > 0 && <p>{t('product.authoring.reassessmentRejectedNext')}</p>}</section>}
    {targets.length > 0 && <section className="target-admission-panel">
      <header><div><h4>{t('product.authoring.targetAdmissionTitle')}</h4><p>{targetAdmissionMode === 'strict' ? t('product.authoring.strictAdmissionHint') : t('product.authoring.advancedAdmissionHint')}</p></div><div className="target-admission-counts"><span className="is-admitted">{t('product.authoring.targetAdmittedCount', { count: admittedCount })}</span><span className="is-pending">{t('product.authoring.targetPendingCount', { count: pendingTargets.length })}</span><span className="is-rejected">{t('product.authoring.targetRejectedCount', { count: rejectedCount })}</span>{historicalTargets.length > 0 && <span>{t('product.authoring.targetHistoricalCount', { count: historicalTargets.length })}</span>}</div></header>
      <div className="authoring-actions">
        <SegmentedControl label={t('product.authoring.admissionMode')} value={targetAdmissionMode} onChange={(value) => { setTargetAdmissionMode(value); setBatchAdmissionTargetIds([]); setBatchAdmissionReason('') }} options={[{ value: 'strict', label: t('product.authoring.strictAdmission') }, { value: 'advanced', label: t('product.authoring.advancedAdmission') }]} />
        <label className="reviewer-field"><span>{t('product.authoring.reviewer')}</span><input value={reviewer} onChange={(event) => setReviewer(event.target.value)} /></label>
      </div>
      {pendingTargets.length > 0 ? <div className="target-admission-workspace">
        <label className="target-search"><span>{t('product.authoring.searchTargets')}</span><div><Search size={14} /><input value={targetSearch} onChange={(event) => setTargetSearch(event.target.value)} placeholder={t('product.authoring.searchTargetsPlaceholder')} /></div><small>{t('product.authoring.targetWindow', { shown: pendingTargetMatches.length, total: pendingTargets.length })}</small></label>
        <div className="target-window-shell">
          <select className="target-window" size={Math.min(6, Math.max(2, pendingTargetWindow.length))} value={admissionTarget?.target_id ?? ''} onChange={(event) => setAdmissionTargetId(event.target.value)}>{pendingTargetWindow.map((target) => { const summary = sourceSummary(target); return <option value={target.target_id} key={target.target_id}>{targetLabel(target.capability)} · {summary.title}</option> })}</select>
          <div className="target-window-navigation"><Button variant="quiet" disabled={targetWindowOffset === 0} onClick={() => setTargetWindowOffset((value) => Math.max(0, value - TARGET_WINDOW_SIZE))}>{t('product.authoring.previousTargets')}</Button><span>{t('product.authoring.targetRange', { start: pendingTargetMatches.length ? targetWindowOffset + 1 : 0, end: Math.min(targetWindowOffset + pendingTargetWindow.length, pendingTargetMatches.length), total: pendingTargetMatches.length })}</span><Button variant="quiet" disabled={targetWindowOffset + TARGET_WINDOW_SIZE >= pendingTargetMatches.length} onClick={() => setTargetWindowOffset((value) => value + TARGET_WINDOW_SIZE)}>{t('product.authoring.nextTargets')}</Button></div>
        </div>
        {admissionTarget && <div className="target-admission-detail">
          <div><b>{targetLabel(admissionTarget.capability)}</b><small>{t('product.authoring.primaryEvidenceCount', { count: admissionTarget.primary_object_ids.length })} · {t('product.authoring.contextEvidenceCount', { count: admissionTarget.context_object_ids.length })}</small>{admissionTarget.admission_assessments.at(-1) && <p>{admissionAssessmentReason(admissionTarget.admission_assessments.at(-1)!)}</p>}</div>
          <div className="target-admission-source-actions"><Button variant="quiet" onClick={() => toggleTargetPreview(admissionTarget.target_id)}><Eye size={14} />{expandedSourceIds[admissionTarget.target_id] ? t('product.authoring.hideSourcePreview') : t('product.authoring.viewSourcePreview')}</Button><Button variant="quiet" onClick={() => void openAuthoringDocument(sourceHighlightsForTarget(admissionTarget))}><FileText size={14} />{t('product.authoring.openFullSource')}</Button></div>
          {expandedSourceIds[admissionTarget.target_id] && <AuthoringSourcePreview preview={targetPreviews[admissionTarget.target_id]} loading={previewLoadingIds[admissionTarget.target_id]} />}
          <label><span>{t('product.authoring.admissionReason')}</span><textarea rows={2} value={admissionReasons[admissionTarget.target_id] ?? ''} onChange={(event) => setAdmissionReasons((current) => ({ ...current, [admissionTarget.target_id]: event.target.value }))} /></label>
          <div><Button disabled={busy || !reviewer.trim() || !(admissionReasons[admissionTarget.target_id] ?? '').trim()} onClick={() => void reviewTargetAdmission(admissionTarget, 'FAIL')}>{t('product.authoring.rejectTarget')}</Button><Button variant="primary" disabled={busy || !reviewer.trim() || !(admissionReasons[admissionTarget.target_id] ?? '').trim()} onClick={() => void reviewTargetAdmission(admissionTarget, 'PASS')}>{t('product.authoring.admitTarget')}</Button></div>
        </div>}
        {targetAdmissionMode === 'advanced' && <div className="target-admission-detail">
          <b>{t('product.authoring.advancedCoverageTitle')}</b>
          <p>{t('product.authoring.advancedCoverageHint')}</p>
          <div className="target-batch-selection">{pendingTargetWindow.map((target) => <label key={target.target_id}><input type="checkbox" checked={batchAdmissionTargetIds.includes(target.target_id)} onChange={(event) => setBatchAdmissionTargetIds((current) => event.target.checked ? [...new Set([...current, target.target_id])] : current.filter((targetId) => targetId !== target.target_id))} />{targetLabel(target.capability)} · {sourceSummary(target).title}</label>)}</div>
          <label><span>{t('product.authoring.batchAdmissionReason')}</span><textarea rows={2} value={batchAdmissionReason} onChange={(event) => setBatchAdmissionReason(event.target.value)} /></label>
          <Button variant="primary" disabled={busy || !reviewer.trim() || !batchAdmissionReason.trim() || !batchAdmissionTargetIds.length} onClick={() => void batchAdmitTargets()}>{t('product.authoring.batchAdmitTargets', { count: batchAdmissionTargetIds.length })}</Button>
        </div>}
      </div> : <p className="target-admission-empty"><CheckCircle2 size={15} />{t('product.authoring.noPendingTargets')}</p>}
      {terminalTargets.length > 0 && <DisclosureSection title={t('product.authoring.targetCorrectionTitle')}>
        <p className="field-note">{t('product.authoring.targetCorrectionHint')}</p>
        <label className="target-search"><span>{t('product.authoring.targetCorrectionSearch')}</span><div><Search size={14} /><input value={correctionTargetSearch} onChange={(event) => setCorrectionTargetSearch(event.target.value)} placeholder={t('product.authoring.targetCorrectionSearchPlaceholder')} /></div><small>{t('product.authoring.targetWindow', { shown: correctionTargetMatches.length, total: terminalTargets.length })}</small></label>
        <div className="target-window-shell">
          <select className="target-window" size={Math.min(6, Math.max(2, correctionTargetWindow.length))} aria-label={t('product.authoring.targetCorrectionTarget')} value={correctionTarget?.target_id ?? ''} onChange={(event) => setCorrectionTargetId(event.target.value)}>{correctionTargetWindow.map((target) => { const summary = sourceSummary(target); return <option key={target.target_id} value={target.target_id}>{targetLabel(target.capability)} · {summary.title} · …{target.target_id.slice(-8)} · v{target.revision_number ?? 1} · {target.admission_state}</option> })}</select>
          <div className="target-window-navigation"><Button variant="quiet" disabled={correctionTargetWindowOffset === 0} onClick={() => setCorrectionTargetWindowOffset((value) => Math.max(0, value - TARGET_WINDOW_SIZE))}>{t('product.authoring.previousTargets')}</Button><span>{t('product.authoring.targetRange', { start: correctionTargetMatches.length ? correctionTargetWindowOffset + 1 : 0, end: Math.min(correctionTargetWindowOffset + correctionTargetWindow.length, correctionTargetMatches.length), total: correctionTargetMatches.length })}</span><Button variant="quiet" disabled={correctionTargetWindowOffset + TARGET_WINDOW_SIZE >= correctionTargetMatches.length} onClick={() => setCorrectionTargetWindowOffset((value) => value + TARGET_WINDOW_SIZE)}>{t('product.authoring.nextTargets')}</Button></div>
        </div>
        {correctionTarget && <>
        <label><span>{t('product.authoring.targetCorrectionReason')}</span><textarea rows={2} value={correctionReason} onChange={(event) => setCorrectionReason(event.target.value)} /></label>
        <Button disabled={busy || !reviewer.trim() || !correctionReason.trim()} onClick={() => void createTargetCorrection()}>{t('product.authoring.createTargetCorrection')}</Button>
        </>}
        {!correctionTarget && <p className="target-admission-empty">{t('product.authoring.noCorrectionTargetsMatch')}</p>}
        {historicalTargets.length > 0 && <div className="target-revision-history"><b>{t('product.authoring.revisionHistory')}</b>{historicalTargets.map((target) => <details key={target.target_id}><summary>{targetLabel(target.capability)} · v{target.revision_number ?? 1} · {target.admission_state}</summary><p>{target.revision_reason ?? targetRationale(target.rationale)}</p><ul>{target.admission_assessments.map((assessment) => <li key={assessment.assessment_id}><span>{assessment.assessment_result} · {assessment.audit_method} · {assessment.assessor_identity}</span><p>{admissionAssessmentReason(assessment)}</p></li>)}</ul></details>)}</div>}
      </DisclosureSection>}
    </section>}
    {dataset && !workspaceLoading && <div className="docx-source-switch"><span>{dataset.source.original_filename}</span><label className="docx-select-button docx-select-button--compact"><Upload size={14} /><span>{t('product.authoring.chooseAnotherDocx')}</span><input type="file" accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document" onChange={handleUploadInput} disabled={busy} /></label></div>}
    {targets.length > 0 && <section className="generation-panel">
      <header><h4>{t('product.authoring.generationTitle')}</h4></header>
      <div className="generation-controls">
        <label><span>{t('product.authoring.generationType')}</span><select value={generationCapability} onChange={(event) => setGenerationCapability(event.target.value)} disabled={busy || workspaceLoading || generationJobActive}><option value="all">{t('product.authoring.allTypes')}</option>{generationCategories.map((capability) => <option value={capability} key={capability}>{targetLabel(capability)}</option>)}</select></label>
        <label><span>{t('product.authoring.generationCount')}</span><input type="number" min="1" max={Math.max(1, generationLimit)} value={generationLimit ? requestedGenerationCount : 0} onChange={(event) => { const raw = Number(event.target.value); setGenerationCount(Number.isFinite(raw) ? Math.min(Math.max(1, raw), Math.max(1, generationLimit)) : 1) }} disabled={busy || workspaceLoading || generationJobActive || generationLimit === 0} /><small>{t('product.authoring.generationLimit', { count: generationLimit })}</small></label>
        <Button variant="primary" disabled={busy || workspaceLoading || generationJobActive || generationLimit === 0} onClick={() => void generateBatch()}><Sparkles size={15} />{t('product.authoring.generateBatch', { count: requestedGenerationCount })}</Button>
      </div>
    </section>}
    {generationJob && <section className="generation-job-panel" aria-live="polite">
      <div><b>{t('product.authoring.batchJobTitle')}</b><span>{t('product.authoring.batchJobProgress', { completed: generationProgress.completed, total: generationProgress.total })}</span>{generationProgress.running > 0 && <span>{t('product.authoring.batchJobRunning', { count: generationProgress.running })}</span>}</div>
      <p>{t(`product.authoring.batchState.${generationJob.state}` as MessageKey)}</p>
      {generationJobFailed > 0 && <ul>{generationJob.items.filter((item) => item.state === 'failed').map((item) => <li key={item.target_id}><b>{targetLabel(targetById.get(item.target_id)?.capability ?? 'source')}</b><span>{item.error_code}: {item.error_detail}</span></li>)}</ul>}
      <div className="generation-job-panel__actions">
        {generationJobActive && <Button variant="quiet" disabled={busy || generationJob.cancel_requested} onClick={() => void cancelGenerationBatch()}>{t('product.authoring.cancelBatch')}</Button>}
        {!generationJobActive && generationJob.items.some((item) => ['failed', 'cancelled'].includes(item.state)) && <Button variant="primary" disabled={busy} onClick={() => void retryGenerationBatch()}><RefreshCw size={14} />{t('product.authoring.retryFailed')}</Button>}
      </div>
    </section>}
    {manualTarget && <DisclosureSection title={t('product.authoring.manualQuestionTitle')}>
      <div className="manual-question-form">
        <label className="target-search"><span>{t('product.authoring.manualQuestionTarget')}</span><div><Search size={14} /><input value={manualTargetSearch} onChange={(event) => setManualTargetSearch(event.target.value)} placeholder={t('product.authoring.searchTargetsPlaceholder')} disabled={busy || generationJobActive} /></div><small>{t('product.authoring.targetWindow', { shown: manualTargetMatches.length, total: usableTargets.length })}</small></label>
        <div className="target-window-shell">
          <select className="target-window" size={Math.min(6, Math.max(2, manualTargetWindow.length))} value={manualTargetWindow.some((target) => target.target_id === manualTarget.target_id) ? manualTarget.target_id : ''} onChange={(event) => setManualTargetId(event.target.value)} disabled={busy || generationJobActive}>{manualTargetWindow.map((target) => { const summary = sourceSummary(target); return <option key={target.target_id} value={target.target_id}>{targetLabel(target.capability)} · {summary.title}</option> })}</select>
          <div className="target-window-navigation"><Button variant="quiet" disabled={manualTargetWindowOffset === 0 || busy || generationJobActive} onClick={() => setManualTargetWindowOffset((value) => Math.max(0, value - TARGET_WINDOW_SIZE))}>{t('product.authoring.previousTargets')}</Button><span>{t('product.authoring.targetRange', { start: manualTargetMatches.length ? manualTargetWindowOffset + 1 : 0, end: Math.min(manualTargetWindowOffset + manualTargetWindow.length, manualTargetMatches.length), total: manualTargetMatches.length })}</span><Button variant="quiet" disabled={manualTargetWindowOffset + TARGET_WINDOW_SIZE >= manualTargetMatches.length || busy || generationJobActive} onClick={() => setManualTargetWindowOffset((value) => value + TARGET_WINDOW_SIZE)}>{t('product.authoring.nextTargets')}</Button></div>
        </div>
        <div className="target-admission-source-actions"><Button variant="quiet" onClick={() => toggleTargetPreview(manualTarget.target_id)}><Eye size={14} />{expandedSourceIds[manualTarget.target_id] ? t('product.authoring.hideSourcePreview') : t('product.authoring.viewSourcePreview')}</Button><Button variant="quiet" onClick={() => void openAuthoringDocument(sourceHighlightsForTarget(manualTarget))}><FileText size={14} />{t('product.authoring.openFullSource')}</Button></div>
        {expandedSourceIds[manualTarget.target_id] && <AuthoringSourcePreview preview={targetPreviews[manualTarget.target_id]} loading={previewLoadingIds[manualTarget.target_id]} />}
        <label><span>{t('product.authoring.question')}</span><textarea value={manualQuestion} rows={2} onChange={(event) => setManualQuestion(event.target.value)} placeholder={t('product.authoring.manualQuestionPlaceholder')} /></label>
        <label><span>{t('product.authoring.proposedAnswer')}</span><textarea value={manualCandidateAnswer} rows={2} onChange={(event) => setManualCandidateAnswer(event.target.value)} placeholder={t('product.authoring.manualAnswerPlaceholder')} /></label>
        <div className="authoring-actions"><Button disabled={busy || generationJobActive || !manualQuestion.trim()} onClick={() => void createManual(manualTarget)}>{t('product.authoring.addManualQuestion')}</Button></div>
      </div>
    </DisclosureSection>}
    {candidates.length > 0 && <section className="candidate-review-section">
      <header><div><h4>{t('product.authoring.humanReview')}</h4><p>{t('product.authoring.reviewBeforeApproval')}</p></div><label className="reviewer-field"><span>{t('product.authoring.reviewer')}</span><input value={reviewer} onChange={(event) => setReviewer(event.target.value)} /></label><Button variant="quiet" disabled={busy || qualityJobActive || !candidates.some((candidate) => candidate.state === 'review_required')} onClick={() => void createQualityAssessmentJob()}><BrainCircuit size={14} />{t('product.authoring.runQualityAssist')}</Button></header>
      {qualityJob && <section className="quality-job-panel" aria-live="polite"><div><b>{t('product.authoring.qualityJobTitle')}</b><span>{t('product.authoring.qualityJobProgress', { completed: qualityProgress.completed, total: qualityProgress.total })}</span></div><p>{t(`product.authoring.batchState.${qualityJob.state}` as MessageKey)}</p>{qualityProgress.failed > 0 && <ul>{qualityJob.items.filter((item) => item.state === 'failed').map((item) => <li key={item.candidate_id}>{item.candidate_id}: {item.error_detail || item.error_code}</li>)}</ul>}<div>{qualityJobActive && <Button variant="quiet" disabled={busy || qualityJob.cancel_requested} onClick={() => void cancelQualityAssessmentJob()}>{t('product.authoring.cancelQuality')}</Button>}{!qualityJobActive && qualityRetryable && <Button variant="quiet" disabled={busy} onClick={() => void retryQualityAssessmentJob()}>{t('product.authoring.retryQuality')}</Button>}</div></section>}
      <div className="candidate-list">{candidates.map((candidate, index) => {
        const resolution = currentResolution(candidate)
        const answer = canonicalAnswerEditorText(resolution)
        const questionChanged = (edits[candidate.candidate_id] ?? candidate.question) !== candidate.question
        const originalAnswer = answerText(candidate)
        const answerChanged = Boolean(candidate.answer_evidence && (answerEdits[candidate.candidate_id] ?? answer) !== originalAnswer)
        const resolutionChanged = Boolean(resolutionEdits[candidate.candidate_id])
        const candidateHasUnsavedChanges = questionChanged || answerChanged || resolutionChanged
        const quality = qualityForPresentation(currentQualityAssessment(candidate.candidate_id))
        const verified = qualityDimensions[candidate.candidate_id] ?? {}
        const candidateAlternativeReviews = alternativeReviews[candidate.candidate_id] ?? {}
        const qualityReady = Boolean(
          !candidateHasUnsavedChanges && quality && qualityReasons[candidate.candidate_id]?.trim() &&
          requiredQualityDimensions.every((dimension) => verified[dimension]) &&
          quality.alternative_candidates.every((alternative) => {
            const value = candidateAlternativeReviews[alternative.alternative_id]
            return value?.decision && value.decision !== 'equivalent' && value.reason.trim()
          }),
        )
        const candidateTerminal = ['approved', 'rejected'].includes(candidate.state)
        return <article className={`candidate-card${candidateTerminal ? ' candidate-card--readonly' : ''}`} key={candidate.candidate_id}>
          <div className="candidate-card__header"><span>{t('product.authoring.candidateNumber', { index: index + 1 })}</span><span className="candidate-card__state">{stateLabel(candidate.state)}</span><span>{gateSummary(candidate)}</span></div>
          <div className="candidate-card__fields">
            <label><span>{t('product.authoring.question')}</span><textarea readOnly={candidateTerminal} value={edits[candidate.candidate_id] ?? candidate.question} onChange={(event) => setEdits((current) => ({ ...current, [candidate.candidate_id]: event.target.value }))} rows={2} /></label>
            {candidate.answer_evidence ? resolution?.answer_kind === 'abstain' ? <section className="candidate-card__missing"><b>{t('product.authoring.abstainAnswer')}</b><p>{resolution.negative_rationale || t('product.authoring.abstainRationaleMissing')}</p></section> : <label><span>{t('product.authoring.proposedAnswer')}</span><textarea readOnly={candidateTerminal} value={answerEdits[candidate.candidate_id] ?? answer} onChange={(event) => setAnswerEdits((current) => ({ ...current, [candidate.candidate_id]: event.target.value }))} rows={2} /></label> : <section className="candidate-card__missing"><b>{t('product.authoring.answerPending')}</b><div className="candidate-answer-inline"><Button variant="quiet" onClick={() => void generateAnswer(candidate)} disabled={busy || candidateTerminal}>{t('product.authoring.generateAnswer')}</Button><input readOnly={candidateTerminal} value={answerDrafts[candidate.candidate_id] ?? ''} onChange={(event) => setAnswerDrafts((current) => ({ ...current, [candidate.candidate_id]: event.target.value }))} placeholder={t('product.authoring.answerPlaceholder')} /><Button onClick={() => void resolveManual(candidate)} disabled={busy || candidateTerminal || !(answerDrafts[candidate.candidate_id] ?? '').trim()}>{t('product.authoring.saveAnswer')}</Button></div></section>}
          </div>
          {candidate.gates.length > 0 && <details className="candidate-gates"><summary>{t('product.authoring.gateDetails')} · {gateSummary(candidate)}</summary>{candidate.gates.map((gate) => <article key={gate.gate_id} className={`candidate-gate candidate-gate--${gate.status.toLocaleLowerCase()}`}><span>{gateStatusLabel(gate.status)}</span><div><b>{gateLabel(gate.gate_id)}</b><details><summary>{t('product.authoring.gateTechnicalDetails')}</summary><p>{gate.message}</p><code>{gate.gate_id}</code>{gate.details && Object.keys(gate.details).length > 0 && <code>{JSON.stringify(gate.details)}</code>}</details></div></article>)}</details>}
          {resolution && <details className="gold-editor"><summary>{t('product.authoring.goldEditorTitle')}</summary><fieldset disabled={candidateTerminal}><div className="gold-editor__grid"><label><span>{t('product.authoring.answerKind')}</span><select value={resolution.answer_kind} onChange={(event) => changeAnswerKind(candidate, event.target.value as AuthoringResolution['answer_kind'])}>{answerKindOptions.map((item) => <option value={item.value} key={item.value}>{item.label}</option>)}</select></label><label><span>{t('product.authoring.acceptedValues')}</span><textarea rows={2} value={(resolution.accepted_values ?? []).join('\n')} placeholder={t('product.authoring.onePerLine')} onChange={(event) => updateResolution(candidate, { accepted_values: event.target.value.split('\n').map((value) => value.trim()).filter(Boolean) })} /></label></div><div className="gold-evidence-editor"><header><b>{t('product.authoring.evidenceGroups')}</b><Button variant="quiet" onClick={() => updateResolution(candidate, { evidence: [...(resolution.evidence ?? []), { source_object_id: '', required_group: `group-${(resolution.evidence?.length ?? 0) + 1}`, near_miss_object_ids: [] }] })}><Plus size={13} />{t('product.authoring.addEvidence')}</Button></header>{(resolution.evidence ?? []).map((evidence, evidenceIndex) => <div className="gold-evidence-editor__row" key={`${candidate.candidate_id}-evidence-${evidenceIndex}`}><label><span>{t('product.authoring.evidenceObjectId')}</span><input value={evidence.source_object_id} onChange={(event) => updateResolution(candidate, { evidence: (resolution.evidence ?? []).map((item, itemIndex) => itemIndex === evidenceIndex ? { ...item, source_object_id: event.target.value } : item) })} /></label><label><span>{t('product.authoring.requiredGroup')}</span><input value={evidence.required_group ?? 'group-1'} onChange={(event) => updateResolution(candidate, { evidence: (resolution.evidence ?? []).map((item, itemIndex) => itemIndex === evidenceIndex ? { ...item, required_group: event.target.value } : item) })} /></label><label><span>{t('product.authoring.nearMissIds')}</span><input value={(evidence.near_miss_object_ids ?? []).join(', ')} onChange={(event) => updateResolution(candidate, { evidence: (resolution.evidence ?? []).map((item, itemIndex) => itemIndex === evidenceIndex ? { ...item, near_miss_object_ids: event.target.value.split(',').map((value) => value.trim()).filter(Boolean) } : item) })} /></label><Button variant="quiet" className="button--danger" aria-label={t('product.authoring.removeEvidence')} onClick={() => updateResolution(candidate, { evidence: (resolution.evidence ?? []).filter((_, itemIndex) => itemIndex !== evidenceIndex) })}><Trash2 size={13} /></Button></div>)}</div><div className="gold-editor__grid"><label><span>{t('product.authoring.negativeScopeIds')}</span><textarea rows={2} value={(resolution.negative_scope_object_ids ?? []).join('\n')} placeholder={t('product.authoring.onePerLine')} onChange={(event) => updateResolution(candidate, { negative_scope_object_ids: event.target.value.split('\n').map((value) => value.trim()).filter(Boolean) })} /></label><label><span>{t('product.authoring.negativeRationale')}</span><textarea rows={2} value={resolution.negative_rationale ?? ''} onChange={(event) => updateResolution(candidate, { negative_rationale: event.target.value || null })} /></label></div></fieldset></details>}
          <div className="candidate-card__source"><Button variant="quiet" onClick={() => void openAuthoringDocument(sourceHighlightsForCandidate(candidate))}><Eye size={14} />{t('product.authoring.viewSourcePreview')}</Button></div>
          {candidate.state === 'review_required' && <details className="human-quality-panel"><summary>{t('product.authoring.humanQualityTitle')}</summary><div className="human-quality-panel__body">{qualityLoadingIds[candidate.candidate_id] ? <p>{t('product.authoring.qualityLoading')}</p> : !quality ? <div className="human-quality-panel__empty"><p>{t('product.authoring.loadQualityHint')}</p><div><Button onClick={() => void loadQualityAssessments(candidate)}>{t('product.authoring.loadQuality')}</Button><Button variant="primary" onClick={() => void refreshStructuralQualityAssessment(candidate)}><RefreshCw size={13} />{t('product.authoring.refreshStructuralQuality')}</Button></div></div> : <><section className="quality-assessment-summary"><div><b>{t('product.authoring.latestAssessment')}</b><StatusBadge state={quality.assessment_result} /></div><p>{quality.overall_reason}</p><small>{assessmentSourceLabel(quality.audit_method)}</small><details className="quality-technical-details"><summary>{t('product.authoring.assessmentTechnicalDetails')}</summary><code>{quality.audit_method} · {quality.assessor_identity}</code></details></section><fieldset className="quality-checklist"><legend>{t('product.authoring.qualityChecklist')}</legend>{requiredQualityDimensions.map((dimension) => { const automated = quality.findings.find((finding) => finding.dimension === dimension); return <label key={dimension}><input type="checkbox" checked={verified[dimension] === true} onChange={(event) => setQualityDimensions((current) => ({ ...current, [candidate.candidate_id]: { ...current[candidate.candidate_id], [dimension]: event.target.checked } }))} /><span><b>{t(`product.authoring.qualityDimension.${dimension}` as MessageKey)}</b><small>{automated?.reason ?? t('product.authoring.independentVerification')}</small></span></label>})}</fieldset>{quality.alternative_candidates.length > 0 && <section className="alternative-review"><header><b>{t('product.authoring.alternativeEvidenceTitle')}</b><span>{quality.alternative_candidates.length}</span></header>{quality.alternative_candidates.map((alternative) => { const current = candidateAlternativeReviews[alternative.alternative_id]; return <article key={alternative.alternative_id}><div><code>{alternative.canonical_object_id}</code><p>{alternative.rationale}</p></div><Button variant="quiet" onClick={() => void openAuthoringDocument([{ id: alternative.alternative_id, label: t('product.authoring.alternativeEvidence'), tone: 'near-miss', objectIds: [alternative.canonical_object_id] }])}><Eye size={13} />{t('product.authoring.viewSourcePreview')}</Button><label><span>{t('product.authoring.alternativeDecision')}</span><select value={current?.decision ?? ''} onChange={(event) => setAlternativeReviews((values) => ({ ...values, [candidate.candidate_id]: { ...(values[candidate.candidate_id] ?? {}), [alternative.alternative_id]: { decision: event.target.value as 'equivalent' | 'not_equivalent' | 'supporting_only', reason: current?.reason ?? '' } } }))}><option value="">{t('product.authoring.chooseDecision')}</option><option value="not_equivalent">{t('product.authoring.notEquivalent')}</option><option value="supporting_only">{t('product.authoring.supportingOnly')}</option><option value="equivalent">{t('product.authoring.equivalent')}</option></select></label><label><span>{t('product.authoring.reviewReason')}</span><input value={current?.reason ?? ''} disabled={!current?.decision} onChange={(event) => { if (!current?.decision) return; setAlternativeReviews((values) => ({ ...values, [candidate.candidate_id]: { ...(values[candidate.candidate_id] ?? {}), [alternative.alternative_id]: { decision: current.decision, reason: event.target.value } } })) }} /></label>{current?.decision === 'equivalent' && <Button onClick={() => addAlternativeToGold(candidate, alternative.canonical_object_id)}><Plus size={13} />{t('product.authoring.addAlternativeToGold')}</Button>}</article>})}</section>}<label className="human-quality-reason"><span>{t('product.authoring.verificationReason')}</span><textarea rows={2} value={qualityReasons[candidate.candidate_id] ?? ''} onChange={(event) => setQualityReasons((current) => ({ ...current, [candidate.candidate_id]: event.target.value }))} placeholder={t('product.authoring.verificationReasonPlaceholder')} /></label><div className="human-quality-panel__status"><span>{t('product.authoring.verifiedDimensions', { count: requiredQualityDimensions.filter((dimension) => verified[dimension]).length, total: requiredQualityDimensions.length })}</span>{quality.alternative_candidates.some((alternative) => candidateAlternativeReviews[alternative.alternative_id]?.decision === 'equivalent') && <strong>{t('product.authoring.equivalentMustBeGold')}</strong>}<Button variant="primary" onClick={() => void review(candidate, 'accept')} disabled={busy || !qualityReady || !canSubmitAuthoringReview(dataset?.authoring_dataset_id, reviewer)}>{t('product.authoring.approve')}</Button></div></>}</div></details>}
          {!['approved', 'rejected'].includes(candidate.state) && <div className="candidate-card__actions">{candidateHasUnsavedChanges && <span className="candidate-card__unsaved" role="status"><CircleAlert size={14} />{t('product.authoring.saveBeforeReview')}</span>}<Button onClick={() => void edit(candidate)} disabled={busy || !candidateHasUnsavedChanges}>{t('product.authoring.saveEdit')}</Button><Button onClick={() => void review(candidate, 'reject')} disabled={busy || candidateHasUnsavedChanges || !canSubmitAuthoringReview(dataset?.authoring_dataset_id, reviewer)}>{t('product.authoring.reject')}</Button></div>}
        </article>
      })}</div>
    </section>}
    {hasApprovedCandidate && <section className="publication-panel publication-panel--direct"><header><div><h4>{t('product.authoring.publishTitle')}</h4><small>{t('product.authoring.publishHint')}</small></div><ShieldCheck size={19} /></header><div className="publication-controls publication-controls--direct"><label className="publication-version"><span>{t('product.authoring.datasetName')}</span><input value={releaseName} onChange={(event) => setReleaseName(event.target.value)} placeholder={dataset?.source.original_filename.replace(/\.docx$/i, '') || t('product.authoring.datasetName')} /></label><label className="publication-version"><span>{t('product.authoring.version')}</span><input value={releaseVersion} onChange={(event) => setReleaseVersion(event.target.value)} placeholder="1.0.0" /></label><Button variant="primary" disabled={busy || anyAuthoringJobActive || !reviewer.trim() || !releaseName.trim() || !releaseVersion.trim()} onClick={() => void publishFormalRelease()}><ShieldCheck size={15} />{t('product.authoring.publish')}</Button></div></section>}
    {message && <p className="product-message"><CheckCircle2 size={15} /> {message}</p>}
    {error && <ErrorBanner message={error} />}
  </div>
}

function productSystemCredentialPurposeMessageKey(environmentKey: string): MessageKey {
  const keyByPurpose = {
    service_access: 'product.systems.serviceCredential',
    generation: 'product.systems.generationCredential',
    query_generation: 'product.systems.queryCredential',
    embedding: 'product.systems.embeddingCredential',
    other: 'product.systems.otherCredential',
  } as const
  return keyByPurpose[productSystemCredentialPurpose(environmentKey)]
}

function productSystemSecretOperationKey(systemId: string, environmentKey: string): string {
  return `${systemId}\u001f${environmentKey}`
}

export function SavedSystemCredentials({ system, busyKey, disabled, onRevoke }: {
  system: Pick<ProductSystemSummary, 'system_id' | 'display_name' | 'secret_keys'>
  busyKey: string
  disabled: boolean
  onRevoke: (environmentKey: string) => void
}) {
  const { t } = useLocale()
  const secretKeys = Array.from(new Set(system.secret_keys)).sort()
  return <section className="system-saved-credentials" aria-label={t('product.systems.savedCredentials')}>
    <div className="system-saved-credentials__heading">
      <b>{t('product.systems.savedCredentials')}</b>
      <small>{t('product.systems.savedCredentialsNote')}</small>
    </div>
    {secretKeys.length === 0
      ? <p className="system-saved-credentials__empty">{t('product.systems.noSavedCredentials')}</p>
      : <ul>{secretKeys.map((environmentKey) => {
        const purpose = t(productSystemCredentialPurposeMessageKey(environmentKey))
        const operationKey = productSystemSecretOperationKey(system.system_id, environmentKey)
        const isRevoking = busyKey === operationKey
        return <li key={environmentKey}>
          <div><span>{purpose}</span><small>{t('product.systems.savedCredentialHidden')}</small></div>
          <Button
            variant="quiet"
            className="button--danger"
            aria-label={t('product.systems.revokeSecretAria', { name: system.display_name, purpose })}
            disabled={disabled}
            onClick={() => onRevoke(environmentKey)}
          ><Trash2 size={13} />{isRevoking ? t('product.systems.revokingSecret') : t('product.systems.revokeSecret')}</Button>
        </li>
      })}</ul>}
  </section>
}

export function ProductSystemsPage({ onChanged }: { onChanged?: () => Promise<void> }) {
  const { t } = useLocale()
  const [profiles, setProfiles] = useState<SystemProfile[]>([])
  const [systems, setSystems] = useState<ProductSystemSummary[]>([])
  const [selected, setSelected] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [provider, setProvider] = useState<'local' | 'docker'>('local')
  const [connectionMode, setConnectionMode] = useState<'managed_worker' | 'direct_service'>('managed_worker')
  const [serviceUrl, setServiceUrl] = useState('http://127.0.0.1:9621')
  const [secretKey, setSecretKey] = useState('')
  const [secretValue, setSecretValue] = useState('')
  const [message, setMessage] = useState('')
  const [messageTone, setMessageTone] = useState<'success' | 'error'>('success')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [testingId, setTestingId] = useState('')
  const [revokingSecret, setRevokingSecret] = useState('')
  const [draftTestResult, setDraftTestResult] = useState<ProductSystemDraftTestResult | null>(null)
  const systemFormBusy = saving || Boolean(testingId) || Boolean(revokingSecret)
  const refresh = async () => { try { const [nextProfiles, nextSystems] = await Promise.all([api.profiles(), api.productSystems()]); setProfiles(nextProfiles); setSystems(nextSystems); setSelected((current) => nextProfiles.some((profile) => `${profile.profile_id}@${profile.profile_version}` === current) ? current : defaultSystemProfileKey(nextProfiles, nextSystems)) } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) } }
  useEffect(() => { void refresh() }, [])
  const visibleProfiles = useMemo(() => {
    const configuredKeys = new Set(systems.map((item) => `${item.profile_id}@${item.profile_version}`))
    const grouped = new Map<string, SystemProfile[]>()
    profiles.forEach((item) => grouped.set(item.profile_id, [...(grouped.get(item.profile_id) ?? []), item]))
    const latestKeys = new Set([...grouped.values()].flatMap((items) => {
      const declared = items.filter((item) => item.is_latest === true)
      return (declared.length ? declared : items.filter((item) => `${item.profile_id}@${item.profile_version}` === defaultSystemProfileKey(items, [])))
        .map((item) => `${item.profile_id}@${item.profile_version}`)
    }))
    return profiles.filter((item) => latestKeys.has(`${item.profile_id}@${item.profile_version}`) || configuredKeys.has(`${item.profile_id}@${item.profile_version}`))
  }, [profiles, systems])
  const latestProfileKeys = useMemo(() => new Set(visibleProfiles.filter((item) => item.is_latest === true || `${item.profile_id}@${item.profile_version}` === defaultSystemProfileKey(profiles.filter((candidate) => candidate.profile_id === item.profile_id), [])).map((item) => `${item.profile_id}@${item.profile_version}`)), [profiles, visibleProfiles])
  const profile = profiles.find((item) => `${item.profile_id}@${item.profile_version}` === selected)
  const configuredProfile = systems.find((item) => item.system_id === profile?.system_id && item.profile_id === profile.profile_id && item.profile_version === profile.profile_version)
  const baselineDisplayName = configuredProfile?.display_name ?? profile?.display_name ?? ''
  const baselineProvider = configuredProfile?.execution_provider ?? 'local'
  const baselineConnectionMode = configuredProfile?.connection_mode ?? 'managed_worker'
  const baselineServiceUrl = configuredProfile?.service_url ?? 'http://127.0.0.1:9621'
  const systemDraftDirty = Boolean(
    secretKey || secretValue ||
    displayName !== baselineDisplayName ||
    provider !== baselineProvider ||
    connectionMode !== baselineConnectionMode ||
    serviceUrl !== baselineServiceUrl
  )
  useEffect(() => {
    setNavigationGuard(systemDraftDirty ? t('product.systems.unsavedLeaveConfirm') : null)
    const preventUnload = (event: BeforeUnloadEvent) => {
      if (!systemDraftDirty) return
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', preventUnload)
    return () => {
      window.removeEventListener('beforeunload', preventUnload)
      setNavigationGuard(null)
    }
  }, [systemDraftDirty, t])
  useEffect(() => { if (profile) setDisplayName(profile.display_name) }, [profile?.profile_id, profile?.profile_version])
  useEffect(() => {
    const configured = systems.find((item) => item.system_id === profile?.system_id && item.profile_id === profile.profile_id && item.profile_version === profile.profile_version)
    setProvider(configured?.execution_provider ?? 'local')
    setConnectionMode(configured?.connection_mode ?? 'managed_worker')
    setServiceUrl(configured?.service_url ?? 'http://127.0.0.1:9621')
    if (configured) setDisplayName(configured.display_name)
  }, [profile?.system_id, profile?.profile_id, profile?.profile_version, systems])
  useEffect(() => { setDraftTestResult(null) }, [selected, displayName, provider, connectionMode, serviceUrl, secretKey, secretValue])
  const selectProfile = (value: string) => {
    if (systemDraftDirty && !window.confirm(t('product.systems.unsavedLeaveConfirm'))) return
    setSelected(value)
    setSecretKey('')
    setSecretValue('')
    if (!profiles.find((item) => `${item.profile_id}@${item.profile_version}` === value)?.direct_service_supported) {
      setConnectionMode('managed_worker')
      setServiceUrl('http://127.0.0.1:9621')
    }
    setDraftTestResult(null)
    setMessage('')
    setError('')
  }
  const connectionPayload = (): SystemConnectionPayload | null => profile ? { system_id: profile.system_id, display_name: displayName || profile.display_name, profile_id: profile.profile_id, profile_version: profile.profile_version, execution_provider: connectionMode === 'direct_service' ? 'local' : provider, connection_mode: connectionMode, service_url: connectionMode === 'direct_service' ? serviceUrl.trim() : null, logical_endpoint_ref: profile.default_logical_endpoint } : null
  const systemMutationError = (cause: unknown) => cause instanceof ApiRequestError && cause.status === 409
    ? t('product.systems.concurrentConflict')
    : cause instanceof Error ? cause.message : String(cause)
  const save = async () => {
    if (systemFormBusy) return
    const connection = connectionPayload()
    if (!connection) return
    if (Boolean(secretKey) !== Boolean(secretValue.trim())) {
      setError(t('product.systems.credentialPairRequired'))
      return
    }
    setSaving(true)
    try { await api.saveProductSystem(connection, secretKey && secretValue ? { [secretKey]: secretValue } : {}, configuredProfile?.updated_at ?? null); setSecretKey(''); setSecretValue(''); setDraftTestResult(null); setMessageTone('success'); setMessage(t('product.systems.saved')); setError(''); await Promise.all([refresh(), onChanged?.()]) } catch (cause) { if (cause instanceof ApiRequestError && cause.status === 409) { setMessageTone('error'); setMessage(t('product.systems.concurrentConflict')); setError(''); await refresh() } else setError(systemMutationError(cause)) }
    finally { setSaving(false) }
  }
  const testDraft = async () => { if (systemFormBusy) return; const connection = connectionPayload(); const confirmMessage = connectionMode === 'direct_service' ? t('product.systems.directTestInvocationConfirm') : t('product.systems.testInvocationConfirm'); if (!connection || !window.confirm(confirmMessage)) return; if (Boolean(secretKey) !== Boolean(secretValue.trim())) { setError(t('product.systems.credentialPairRequired')); return } setTestingId('draft'); try { const value = await api.testProductSystemDraft(connection, secretKey && secretValue ? { [secretKey]: secretValue } : {}); setDraftTestResult(value); setMessageTone(value.status === 'passed' ? 'success' : 'error'); setMessage(value.status === 'passed' ? t('product.systems.draftTestPassed') : t('product.systems.draftTestFailed')); setError('') } catch (cause) { setDraftTestResult(null); setError(cause instanceof Error ? cause.message : String(cause)) } finally { setTestingId('') } }
  const testSaved = async (item: ProductSystemSummary) => {
    if (systemFormBusy) return
    if (!item.profile_available) {
      setMessageTone('error')
      setMessage(t('product.systems.profileUnavailableAction'))
      return
    }
    if (!window.confirm(t(item.connection_mode === 'direct_service' ? 'product.systems.directTestInvocationConfirm' : 'product.systems.testInvocationConfirm'))) return
    setTestingId(item.system_id)
    try { const value = await api.testProductSystem(item.system_id); setMessageTone(value.status === 'passed' ? 'success' : 'error'); setMessage(value.status === 'passed' ? t('product.systems.savedTestPassed') : t('product.systems.savedTestFailed')); setError(''); await Promise.all([refresh(), onChanged?.()]) } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); await Promise.all([refresh(), onChanged?.()]) }
    finally { setTestingId('') }
  }
  const remove = async (item: ProductSystemSummary) => {
    if (systemFormBusy) return
    if (!window.confirm(t('product.systems.deleteConfirm', { name: item.display_name }))) return
    try { await api.deleteProductSystem(item.system_id, item.updated_at); setMessageTone('success'); setMessage(t('product.systems.deleted')); setError(''); await Promise.all([refresh(), onChanged?.()]) }
    catch (cause) { if (cause instanceof ApiRequestError && cause.status === 409) { setMessageTone('error'); setMessage(t('product.systems.concurrentConflict')); setError('') } else setError(systemMutationError(cause)); await Promise.all([refresh(), onChanged?.()]) }
  }
  const draftChecks = draftTestResult ? [
    { id: 'worker', label: connectionMode === 'direct_service' ? t('product.systems.bridgeWorkerCheck') : t('product.systems.workerCheck'), ...draftTestResult.worker },
    { id: 'generation_model', label: connectionMode === 'direct_service' ? t('product.systems.externalServiceCheck') : t('product.systems.generationModelCheck'), ...draftTestResult.model },
    { id: 'embedding_model', label: connectionMode === 'direct_service' ? t('product.systems.provenanceBoundaryCheck') : t('product.systems.embeddingModelCheck'), ...draftTestResult.embedding },
  ].map((check) => {
    const key = productSystemCheckMessageKey(connectionMode, check.id as ProductSystemCheckId, check.status as ProductSystemCheckStatus)
    return { ...check, message: key ? t(key) : check.message }
  }) : []
  const credentialPurposeLabel = (environmentKey: string) => t(productSystemCredentialPurposeMessageKey(environmentKey))
  const credentialOptions = (connectionMode === 'direct_service'
    ? [profile?.direct_service_credential_key].filter((value): value is string => Boolean(value))
    : [...productSystemCredentialEnvironmentKeys])
    .map((value) => ({ value, label: credentialPurposeLabel(value) }))
  const revokeSecret = async (item: ProductSystemSummary, environmentKey: string) => {
    if (systemFormBusy) return
    const purpose = credentialPurposeLabel(environmentKey)
    if (!window.confirm(t('product.systems.revokeSecretConfirm', { name: item.display_name, purpose }))) return
    const operationKey = productSystemSecretOperationKey(item.system_id, environmentKey)
    setRevokingSecret(operationKey)
    setMessage('')
    setError('')
    try {
      const updated = await api.removeProductSystemSecret(item.system_id, environmentKey, item.updated_at)
      setSystems((current) => current.map((system) => system.system_id === updated.system_id ? updated : system))
      setMessageTone('success')
      setMessage(t('product.systems.secretRevoked', { name: item.display_name, purpose }))
      if (onChanged) {
        try { await onChanged() }
        catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
      }
    } catch (cause) {
      const reason = systemMutationError(cause)
      setMessageTone('error')
      setMessage(t('product.systems.secretRevokeFailed', { purpose, reason }))
      if (cause instanceof ApiRequestError && cause.status === 409) await refresh()
    } finally {
      setRevokingSecret('')
    }
  }
  return <>
    <PageHeader title={t('product.systems.title')} />
    <div className="system-setup">
      <Surface tone="inset">
        <header><span><ServerCog size={18} />{t('product.systems.add')}</span></header>
        <div className="authoring-grid">
          <label><span>{t('product.systems.type')}</span><select value={selected} onChange={(event) => selectProfile(event.target.value)} disabled={systemFormBusy}>{visibleProfiles.map((item) => { const key = `${item.profile_id}@${item.profile_version}`; return <option value={key} key={key}>{item.display_name} · {item.profile_version}{latestProfileKeys.has(key) ? '' : ` · ${t('product.systems.legacyProfile')}`}</option> })}</select></label>
          <label><span>{t('product.systems.name')}</span><input value={displayName} disabled={systemFormBusy} onChange={(event) => setDisplayName(event.target.value)} /></label>
          {profile?.direct_service_supported && <label><span>{t('product.systems.connectionMode')}</span><select value={connectionMode} disabled={systemFormBusy} onChange={(event) => { const value = event.target.value as 'managed_worker' | 'direct_service'; setConnectionMode(value); if (value === 'direct_service') setProvider('local') }}><option value="managed_worker">{t('product.systems.managedWorkerMode')}</option><option value="direct_service">{t('product.systems.directServiceMode')}</option></select></label>}
          <label><span>{t('product.systems.execution')}</span><select value={provider} disabled={systemFormBusy || connectionMode === 'direct_service'} onChange={(event) => setProvider(event.target.value as 'local' | 'docker')}><option value="local">{t('product.systems.local')}</option><option value="docker" disabled={!profile?.docker_available}>{t('product.systems.docker')}</option></select></label>
          {profile?.direct_service_supported && connectionMode === 'direct_service' && <label><span>{t('product.systems.serviceUrl')}</span><input type="url" value={serviceUrl} disabled={systemFormBusy} onChange={(event) => setServiceUrl(event.target.value)} placeholder="http://127.0.0.1:9621" /></label>}
        </div>
        <p className="field-note">{connectionMode === 'direct_service' ? t('product.systems.directModeBoundary') : t('product.systems.managedModeBoundary')}</p>
        <p className="field-note">{t(connectionMode === 'direct_service' ? 'product.systems.directProfileScopeNote' : 'product.systems.profileScopeNote')}</p>
        <div className="authoring-actions">
          <Button onClick={() => void save()} disabled={!profile || systemFormBusy}>{saving ? t('product.systems.saving') : t('product.systems.save')}</Button>
          <Button variant="primary" onClick={() => void testDraft()} disabled={!profile || systemFormBusy}>{testingId === 'draft' ? t('product.systems.testingDraft') : t('product.systems.testDraft')}</Button>
        </div>
        <p className="field-note">{t('product.systems.draftTestNote')}</p>
        {draftTestResult && <section className="system-readiness-result" aria-live="polite"><header><div><b>{t('product.systems.draftResult')}</b><small>{t('product.systems.testedAt', { time: draftTestResult.tested_at })}</small></div><StatusBadge state={draftTestResult.status} /></header><div className="system-readiness-checks">{draftChecks.map((check) => <article key={check.id}><div><b>{check.label}</b><StatusBadge state={check.status} /></div><p>{check.message || t('product.systems.noCheckMessage')}</p></article>)}</div><code title={t('product.systems.configDigest')}>{draftTestResult.config_digest}</code></section>}
      </Surface>
      <Surface>
        <header><span>{t('product.systems.configured')}</span></header>
        <div className="resource-list resource-list--compact system-resource-list">
          {systems.map((item) => {
            const messages = item.connection_test_messages ?? {}
            const direct = item.connection_mode === 'direct_service'
            const checks = [
              { id: 'worker', label: direct ? t('product.systems.bridgeWorkerCheck') : t('product.systems.workerCheck'), status: item.worker_test_status ?? 'not_tested', message: messages.worker },
              { id: 'generation_model', label: direct ? t('product.systems.externalServiceCheck') : t('product.systems.generationModelCheck'), status: item.generation_model_test_status ?? 'not_tested', message: messages.generation_model },
              { id: 'embedding_model', label: direct ? t('product.systems.provenanceBoundaryCheck') : t('product.systems.embeddingModelCheck'), status: item.embedding_model_test_status ?? 'not_tested', message: messages.embedding_model },
            ].map((check) => {
              const key = productSystemCheckMessageKey(item.connection_mode, check.id as ProductSystemCheckId, check.status as ProductSystemCheckStatus)
              return { ...check, message: key ? t(key) : check.message }
            })
            return <article key={item.system_id}>
              <header><div><b>{item.display_name}</b><small>{item.profile_id}@{item.profile_version} · {direct ? t('product.systems.directServiceMode') : t('product.systems.managedWorkerMode')} · {item.execution_provider}</small></div><StatusBadge state={!item.profile_available ? 'unavailable' : item.readiness_current ? 'passed' : item.connection_test_status} /></header>
              {direct && <p className="field-note">{t('product.systems.savedDirectBoundary', { url: item.service_url ?? '' })}</p>}
              {!item.profile_available && <p className="system-profile-unavailable" role="status">{t('product.systems.profileUnavailable')}</p>}
              <div className="system-readiness-checks">{checks.map((check) => <article key={check.id}><div><b>{check.label}</b><StatusBadge state={check.status} /></div>{check.message && <p>{check.message}</p>}</article>)}</div>
              <SavedSystemCredentials system={item} busyKey={revokingSecret} disabled={systemFormBusy} onRevoke={(environmentKey) => void revokeSecret(item, environmentKey)} />
              <div className="system-row-actions">
                <small>{!item.profile_available ? t('product.systems.profileUnavailableAction') : item.readiness_current ? t('product.systems.readinessCurrent') : t('product.systems.readinessStale')}</small>
                <Button variant="quiet" disabled={systemFormBusy || !item.profile_available} onClick={() => void testSaved(item)}>{testingId === item.system_id ? t('product.systems.testing') : t('product.systems.testSaved')}</Button>
                <Button variant="quiet" disabled={systemFormBusy} onClick={() => void remove(item)}>{t('product.systems.delete')}</Button>
              </div>
            </article>
          })}
        </div>
      </Surface>
    </div>
    {message && <p className={messageTone === 'error' ? 'product-message product-message--error' : 'product-message'} role="status">{messageTone === 'error' ? <CircleAlert size={15} /> : <CheckCircle2 size={15} />} {message}</p>}
    {error && <ErrorBanner message={error} />}
    <DisclosureSection title={t('product.systems.credentials')}><p className="field-note">{t('product.systems.credentialsNote')}</p><div className="inline-form"><label><span>{t('product.systems.credentialKey')}</span><select value={secretKey} disabled={systemFormBusy} onChange={(event) => setSecretKey(event.target.value)}><option value="">{t('product.systems.selectCredential')}</option>{credentialOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</select></label><label><span>{t('product.systems.credentialValue')}</span><input type="password" value={secretValue} disabled={systemFormBusy} onChange={(event) => setSecretValue(event.target.value)} autoComplete="new-password" /></label></div></DisclosureSection>
  </>
}

const llmStageLabelKeys: Record<LLMStage, MessageKey> = {
  target_discovery: 'product.llm.targetDiscovery',
  question_generation: 'product.llm.questionGeneration',
  answer_evidence: 'product.llm.answerEvidence',
  review_assist: 'product.llm.reviewAssist',
  calibration: 'product.llm.calibration',
  runtime_generation: 'product.llm.runtimeGeneration',
  runtime_embedding: 'product.llm.runtimeEmbedding',
}

type LLMProviderDraft = {
  display_name: string
  kind: LLMProviderKind
  endpoint: string
  api_key: string
}

const emptyLLMProviderDraft: LLMProviderDraft = {
  display_name: '',
  kind: 'ollama',
  endpoint: 'http://127.0.0.1:11434',
  api_key: '',
}

export const llmProviderDraftHasChanges = (draft: LLMProviderDraft): boolean =>
  draft.display_name !== emptyLLMProviderDraft.display_name
  || draft.kind !== emptyLLMProviderDraft.kind
  || draft.endpoint !== emptyLLMProviderDraft.endpoint
  || draft.api_key !== emptyLLMProviderDraft.api_key

type ModelUse = 'chat' | 'embedding'

const uniqueModelNames = (values: Array<string | null | undefined>) => Array.from(new Set(values.map((value) => value?.trim() ?? '').filter(Boolean)))

const modelsForProvider = (provider: LLMProviderConfig, use: ModelUse, selected?: string | null) => {
  const typed = use === 'embedding' ? provider.available_embedding_models : provider.available_chat_models
  // Older persisted configurations do not have typed catalogues yet.  Their
  // flat catalogue is still a safe fallback until the next detection pass.
  return uniqueModelNames([...(typed ?? []), ...((typed?.length ?? 0) ? [] : provider.available_models ?? []), selected])
}

// This is a read-only view of an actual detection result.  It intentionally
// does not include a previously selected stage model, so an undetected
// provider never looks as though it has already returned a catalogue.
const detectedModelGroups = (provider: LLMProviderConfig): Array<{ label: MessageKey; models: string[] }> => {
  const fallback = uniqueModelNames(provider.available_models)
  const chatModels = uniqueModelNames(provider.available_chat_models.length ? provider.available_chat_models : fallback)
  const embeddingModels = uniqueModelNames(provider.available_embedding_models)
  if (!chatModels.length && !embeddingModels.length) return []
  const sameGroups = chatModels.length === embeddingModels.length && chatModels.every((model) => embeddingModels.includes(model))
  if (!embeddingModels.length || sameGroups) return [{ label: 'product.llm.availableModels', models: chatModels }]
  if (!chatModels.length) return [{ label: 'product.llm.embeddingModels', models: embeddingModels }]
  return [
    { label: 'product.llm.chatModels', models: chatModels },
    { label: 'product.llm.embeddingModels', models: embeddingModels },
  ]
}

export const detectedProviderModelCounts = (provider: LLMProviderConfig) => {
  const fallback = uniqueModelNames(provider.available_models)
  const chatModels = uniqueModelNames(provider.available_chat_models.length ? provider.available_chat_models : fallback)
  const embeddingModels = uniqueModelNames(provider.available_embedding_models)
  return {
    total: uniqueModelNames([...chatModels, ...embeddingModels]).length,
    chat: chatModels.length,
    embedding: embeddingModels.length,
  }
}

const bindingModelUse = (stage: LLMStage): ModelUse => stage === 'runtime_embedding' ? 'embedding' : 'chat'

const generatedProviderId = (displayName: string, providers: LLMProviderConfig[]) => {
  const stem = displayName
    .normalize('NFKD')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '') || 'model'
  let candidate = stem
  let index = 2
  const known = new Set(providers.map((provider) => provider.provider_id))
  while (known.has(candidate)) {
    candidate = `${stem}-${index}`
    index += 1
  }
  return candidate
}

export function LLMConfigurationPage() {
  const { t } = useLocale()
  const [config, setConfig] = useState<LLMConfigRevision | null>(null)
  const [providerDraft, setProviderDraft] = useState<LLMProviderDraft>(emptyLLMProviderDraft)
  const [pendingSecrets, setPendingSecrets] = useState<Record<string, string>>({})
  const [showAdd, setShowAdd] = useState(false)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [detecting, setDetecting] = useState('')
  const [measuring, setMeasuring] = useState('')
  const [dirty, setDirty] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    try {
      setConfig(await api.llmConfig())
      setDirty(false)
      setError('')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])
  useEffect(() => {
    setNavigationGuard(dirty ? t('product.llm.unsavedLeaveConfirm') : null)
    const preventUnload = (event: BeforeUnloadEvent) => { if (dirty) event.preventDefault() }
    window.addEventListener('beforeunload', preventUnload)
    return () => { window.removeEventListener('beforeunload', preventUnload); setNavigationGuard(null) }
  }, [dirty, t])
  useEffect(() => {
    if (!message) return
    const timer = window.setTimeout(() => setMessage(''), 3200)
    return () => window.clearTimeout(timer)
  }, [message])

  const providers = config?.providers ?? []
  const llmBusy = saving || detecting !== '' || measuring !== ''
  const providerMap = useMemo(() => new Map(providers.map((provider) => [provider.provider_id, provider])), [providers])
  const updateProvider = (providerId: string, patch: Partial<LLMProviderConfig>) => {
    if (llmBusy) return
    setDirty(true)
    const catalogueChanged = Object.hasOwn(patch, 'endpoint') || Object.hasOwn(patch, 'kind')
    setConfig((current) => current ? {
      ...current,
      providers: current.providers.map((provider) => provider.provider_id === providerId ? {
        ...provider,
        ...patch,
        health_status: 'not_checked',
        health_message: null,
        available_models: catalogueChanged ? [] : provider.available_models,
        available_chat_models: catalogueChanged ? [] : provider.available_chat_models,
        available_embedding_models: catalogueChanged ? [] : provider.available_embedding_models,
        last_checked_at: null,
        latency_status: catalogueChanged ? 'not_checked' : provider.latency_status,
        latency_ms: catalogueChanged ? null : provider.latency_ms,
        last_latency_checked_at: catalogueChanged ? null : provider.last_latency_checked_at,
      } : provider),
    } : current)
  }
  const updateBinding = (stage: LLMStage, patch: Partial<LLMStageBinding>) => {
    if (llmBusy) return
    setDirty(true)
    setConfig((current) => current ? { ...current, bindings: current.bindings.map((binding) => binding.stage === stage ? { ...binding, ...patch } : binding) } : current)
  }
  const openAdd = () => {
    if (llmBusy) return
    setProviderDraft(emptyLLMProviderDraft)
    setShowAdd(true)
    setError('')
  }
  const closeAdd = () => {
    if (llmProviderDraftHasChanges(providerDraft) && !window.confirm(t('product.llm.discardProviderConfirm'))) return
    setShowAdd(false)
  }
  const addProvider = () => {
    if (llmBusy) return
    if (!config || !providerDraft.display_name.trim() || !providerDraft.endpoint.trim()) {
      setError(t('product.llm.validation'))
      return
    }
    if (providerDraft.kind === 'openai_compatible' && !providerDraft.api_key.trim()) {
      setError(t('product.llm.externalKeyRequired'))
      return
    }
    const id = generatedProviderId(providerDraft.display_name, config.providers)
    const provider: LLMProviderConfig = {
      provider_id: id,
      display_name: providerDraft.display_name.trim(),
      kind: providerDraft.kind,
      endpoint: providerDraft.endpoint.trim().replace(/\/$/, ''),
      model: '',
      embedding_model: null,
      enabled: true,
      api_key_configured: false,
      health_status: 'not_checked',
      available_models: [],
      available_chat_models: [],
      available_embedding_models: [],
      health_message: null,
      last_checked_at: null,
      latency_status: 'not_checked',
      latency_ms: null,
      last_latency_checked_at: null,
    }
    setConfig({ ...config, providers: [...config.providers, provider] })
    setDirty(true)
    if (providerDraft.api_key) setPendingSecrets((current) => ({ ...current, [id]: providerDraft.api_key }))
    setShowAdd(false)
  }
  const save = async (): Promise<boolean> => {
    if (!config || llmBusy) return false
    if (!dirty) return true
    const missingKey = config.providers.find((provider) => provider.kind === 'openai_compatible' && !provider.api_key_configured && !pendingSecrets[provider.provider_id]?.trim())
    if (missingKey) {
      setError(t('product.llm.externalKeyRequired'))
      return false
    }
    setSaving(true)
    setError('')
    try {
      const saved = await api.saveLlmConfig({
        base_revision_id: config.revision_id,
        providers: config.providers.map(({ provider_id, display_name, kind, endpoint, model, embedding_model, enabled }) => ({ provider_id, display_name, kind, endpoint, model, embedding_model, enabled })),
        bindings: config.bindings,
        actor: 'local-user',
        reason: 'edited in model settings',
        secrets: pendingSecrets,
      })
      setConfig(saved)
      setPendingSecrets({})
      setDirty(false)
      setMessage(t('product.llm.saved'))
      return true
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
      return false
    } finally {
      setSaving(false)
    }
  }
  const detectProviderModels = async (providerId: string) => {
    if (llmBusy) return
    setDetecting(providerId)
    setMessage('')
    setError('')
    try {
      // An edited endpoint/model must be saved before it can be checked.  A
      // clean check only updates the operational health observation and does
      // not create a needless configuration revision.
      if (dirty && !(await save())) return
      const tested = await api.testLlmProvider(providerId)
      setConfig((current) => current ? { ...current, providers: current.providers.map((provider) => provider.provider_id === providerId ? tested : provider) } : current)
      const counts = detectedProviderModelCounts(tested)
      setMessage(t('product.llm.modelsDetected', {
        count: counts.total,
        chatCount: counts.chat,
        embeddingCount: counts.embedding,
        status: t(`status.${tested.health_status}` as MessageKey),
      }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setDetecting('')
    }
  }
  const measureProviderLatency = async (providerId: string) => {
    if (llmBusy) return
    setMeasuring(providerId)
    setMessage('')
    setError('')
    try {
      // A changed service address needs saving before this operational probe
      // can run against the same provider configuration the user sees.
      if (dirty && !(await save())) return
      const measured = await api.measureLlmProviderLatency(providerId)
      setConfig((current) => current ? { ...current, providers: current.providers.map((provider) => provider.provider_id === providerId ? measured : provider) } : current)
      if (measured.latency_status === 'measured' && measured.latency_ms !== null) {
        setMessage(t('product.llm.latencyMeasured', { latency: measured.latency_ms }))
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setMeasuring('')
    }
  }

  if (loading) return <div className="llm-page"><div className="formal-loading"><span className="loading__bar" /><p>{t('common.checking')}</p></div></div>
  if (!config) return <div className="llm-page">{error && <ErrorBanner message={error} />}</div>

  return <>
    <PageHeader title={t('product.llm.title')} actions={<Button variant="primary" onClick={() => void save()} disabled={!dirty || llmBusy}><CheckCircle2 size={15} />{saving ? t('product.llm.saving') : t('product.llm.save')}</Button>} />
    <div className="llm-page">
      <section className="llm-section">
        <header className="llm-section__header"><div><h2>{t('product.llm.providers')}</h2></div><Button onClick={openAdd} disabled={llmBusy}><Plus size={15} />{t('product.llm.addProvider')}</Button></header>
        <div className="llm-provider-list">{providers.map((provider) => <article className="llm-provider-card" key={provider.provider_id}>
          <header className="llm-provider-card__header"><div className="llm-provider-card__identity"><span className="llm-provider-card__icon"><BrainCircuit size={16} /></span><div><b>{provider.display_name}</b><small>{provider.kind === 'ollama' ? t('product.llm.ollama') : t('product.llm.openaiCompatible')}</small></div></div><StatusBadge state={provider.health_status} /></header>
          <div className="llm-provider-grid">
            <label className="llm-provider-grid__wide"><span>{t('product.llm.endpoint')}</span><input value={provider.endpoint} disabled={llmBusy} onChange={(event) => updateProvider(provider.provider_id, { endpoint: event.target.value })} /></label>
            <label className="llm-provider-enabled"><input type="checkbox" checked={provider.enabled} disabled={llmBusy} onChange={(event) => updateProvider(provider.provider_id, { enabled: event.target.checked })} />{t('product.llm.providerEnabled')}</label>
            {provider.kind === 'openai_compatible' && <label className="llm-provider-grid__wide"><span>{t('product.llm.apiKeyRequired')}</span><input required type="password" autoComplete="new-password" value={pendingSecrets[provider.provider_id] ?? ''} disabled={llmBusy} placeholder={provider.api_key_configured ? t('product.llm.apiKeyConfigured') : t('product.llm.apiKeyEmpty')} onChange={(event) => { if (llmBusy) return; setPendingSecrets((current) => ({ ...current, [provider.provider_id]: event.target.value })); setDirty(true) }} /></label>}
            <div className="llm-provider-grid__wide llm-provider-grid__actions"><Button variant="quiet" onClick={() => void measureProviderLatency(provider.provider_id)} disabled={detecting !== '' || measuring !== '' || saving}>{measuring === provider.provider_id ? <><Gauge size={13} className="spin" />{t('product.llm.measuring')}</> : <><Gauge size={13} />{t('product.llm.measureLatency')}</>}</Button><Button variant="quiet" onClick={() => void detectProviderModels(provider.provider_id)} disabled={detecting !== '' || measuring !== '' || saving}>{detecting === provider.provider_id ? <><RefreshCw size={13} className="spin" />{t('product.llm.testing')}</> : <><RefreshCw size={13} />{t('product.llm.detectModels')}</>}</Button>{provider.latency_status === 'measured' && provider.latency_ms !== null && <span className="llm-latency" title={t('product.llm.latency')}><Gauge size={12} />{provider.latency_ms} ms</span>}{(provider.latency_status === 'unreachable' || provider.latency_status === 'invalid') && <span className="llm-latency llm-latency--failed">{t('product.llm.speedUnavailable')}</span>}</div>
            {detectedModelGroups(provider).length > 0 && <div className="llm-provider-grid__wide llm-provider-catalog">{detectedModelGroups(provider).map((group) => <div className="llm-provider-catalog__group" key={group.label}><span>{t(group.label)}</span><div>{group.models.map((model) => <code key={model}>{model}</code>)}</div></div>)}</div>}
          </div>
        </article>)}</div>
      </section>
      <section className="llm-section">
        <header className="llm-section__header"><div><h2>{t('product.llm.modelConfiguration')}</h2><p className="field-note">{t('product.llm.runtimeSelectedInEvaluation')}</p></div></header>
        <div className="llm-stage-list"><div className="llm-stage-list__head"><span>{t('product.llm.scenario')}</span><span>{t('product.llm.modelProvider')}</span><span>{t('product.llm.selectedModel')}</span></div>{config.bindings.filter((binding) => binding.stage !== 'runtime_generation' && binding.stage !== 'runtime_embedding').map((binding) => {
          const provider = providerMap.get(binding.provider_id)
          const modelUse = bindingModelUse(binding.stage)
          const options = provider ? modelsForProvider(provider, modelUse, binding.model) : []
          return <div className="llm-stage-row" key={binding.stage}><div className="llm-stage-row__name"><b>{t(llmStageLabelKeys[binding.stage])}</b><label className="llm-stage-enabled"><input type="checkbox" checked={binding.enabled} disabled={llmBusy} onChange={(event) => updateBinding(binding.stage, { enabled: event.target.checked })} />{t('product.llm.stageEnabled')}</label></div><select value={binding.provider_id} disabled={llmBusy || !binding.enabled} onChange={(event) => { const nextProvider = providerMap.get(event.target.value); const use = bindingModelUse(binding.stage); const choices = nextProvider ? modelsForProvider(nextProvider, use, use === 'embedding' ? nextProvider.embedding_model : nextProvider.model) : []; updateBinding(binding.stage, { provider_id: event.target.value, model: choices[0] ?? null }) }}>{providers.map((item) => { const itemOptions = modelsForProvider(item, modelUse, modelUse === 'embedding' ? item.embedding_model : item.model); return <option disabled={!itemOptions.length} key={item.provider_id} value={item.provider_id}>{item.display_name}</option> })}</select><select value={binding.model ?? ''} disabled={llmBusy || !binding.enabled || !options.length} onChange={(event) => updateBinding(binding.stage, { model: event.target.value || null })}>{options.length ? options.map((model) => <option value={model} key={model}>{model}</option>) : <option value="">{t('product.llm.detectFirst')}</option>}</select></div>
        } )}</div>
      </section>
      {message && <p className="product-message"><CheckCircle2 size={15} />{message}</p>}
      {error && <ErrorBanner message={error} />}
    </div>
    {showAdd && <Modal title={t('product.llm.addTitle')} closeLabel={t('product.llm.cancel')} onClose={closeAdd} className="llm-provider-modal"><div className="llm-provider-form"><label><span>{t('product.llm.providerName')}</span><input value={providerDraft.display_name} onChange={(event) => setProviderDraft((current) => ({ ...current, display_name: event.target.value }))} /></label><label><span>{t('product.llm.providerType')}</span><select value={providerDraft.kind} onChange={(event) => setProviderDraft((current) => ({ ...current, kind: event.target.value as LLMProviderKind, api_key: event.target.value === 'ollama' ? '' : current.api_key }))}><option value="ollama">{t('product.llm.ollama')}</option><option value="openai_compatible">{t('product.llm.openaiCompatible')}</option></select></label><label className="llm-provider-form__wide"><span>{t('product.llm.endpoint')}</span><input value={providerDraft.endpoint} onChange={(event) => setProviderDraft((current) => ({ ...current, endpoint: event.target.value }))} /></label>{providerDraft.kind === 'openai_compatible' && <label className="llm-provider-form__wide"><span>{t('product.llm.apiKeyRequired')}</span><input required type="password" autoComplete="new-password" value={providerDraft.api_key} onChange={(event) => setProviderDraft((current) => ({ ...current, api_key: event.target.value }))} /></label>}<div className="llm-provider-form__actions"><Button onClick={closeAdd}>{t('product.llm.cancel')}</Button><Button variant="primary" onClick={addProvider}>{t('product.llm.add')}</Button></div></div></Modal>}
  </>
}

const finalizedEvaluationDraftStorageKey = 'rag-eval-webui.finalized-evaluation-drafts'

function finalizedEvaluationDraftIds(): Set<string> {
  try {
    const value = JSON.parse(window.localStorage.getItem(finalizedEvaluationDraftStorageKey) ?? '[]')
    return new Set(Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [])
  } catch {
    return new Set()
  }
}

function rememberFinalizedEvaluationDraft(draftId: string): void {
  try {
    const values = [draftId, ...finalizedEvaluationDraftIds()].slice(0, 100)
    window.localStorage.setItem(finalizedEvaluationDraftStorageKey, JSON.stringify(values))
  } catch {
    // A storage hint must never prevent a server-confirmed evaluation run.
  }
}

export function NewEvaluationPage({ formalDatasets, onQueued }: { formalDatasets: FormalDatasetsResponse; onQueued: () => void }) {
  const { t } = useLocale()
  const [profiles, setProfiles] = useState<SystemProfile[]>([])
  const [systems, setSystems] = useState<ProductSystemSummary[]>([])
  const [modelChoices, setModelChoices] = useState<EvaluationModelChoice[]>([])
  const [embeddingChoices, setEmbeddingChoices] = useState<EvaluationModelChoice[]>([])
  const [datasetValue, setDatasetValue] = useState('')
  const [runName, setRunName] = useState('')
  const [systemId, setSystemId] = useState('')
  const [model, setModel] = useState('')
  const [embedding, setEmbedding] = useState('')
  const [queryMode, setQueryMode] = useState('')
  const [mode, setMode] = useState<'basic' | 'advanced'>('basic')
  const [candidateK, setCandidateK] = useState('')
  const [contextK, setContextK] = useState('')
  const [tokenBudget, setTokenBudget] = useState('')
  const [queryTimeoutSeconds, setQueryTimeoutSeconds] = useState('300')
  const [generateAnswer, setGenerateAnswer] = useState('default')
  const [seed, setSeed] = useState('0')
  const [repetitions, setRepetitions] = useState('1')
  const [draft, setDraft] = useState<EvaluationDraft | null>(null)
  const [preview, setPreview] = useState<ExperimentSpec | null>(null)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [previewBusy, setPreviewBusy] = useState(false)
  const [runBusy, setRunBusy] = useState(false)
  const previewRequest = useRef(0)

  useEffect(() => {
    let cancelled = false
    void Promise.all([api.profiles(), api.productSystems(), api.llmConfig(), api.evaluationDrafts()]).then(([nextProfiles, nextSystems, llmConfig, savedDrafts]) => {
      if (cancelled) return
      const nextModels = evaluationModelChoices(llmConfig.providers, 'chat')
      const nextEmbeddings = evaluationModelChoices(llmConfig.providers, 'embedding')
      setProfiles(nextProfiles)
      setSystems(nextSystems)
      setModelChoices(nextModels)
      setEmbeddingChoices(nextEmbeddings)
      const finalizedIds = finalizedEvaluationDraftIds()
      const restorableCandidates = [...savedDrafts]
        .filter((item) => !item.draft_id || !finalizedIds.has(item.draft_id))
        .sort((left, right) => (right.updated_at ?? right.created_at ?? '').localeCompare(left.updated_at ?? left.created_at ?? ''))
      const restorableDraft = restorableCandidates
        .find((item) => isEvaluationDraftRestorable(item, formalDatasets.releases, nextSystems, nextModels, nextEmbeddings))
      if (restorableDraft) {
        const adapter = restorableDraft.adapter_overrides
        const query = restorableDraft.query_overrides
        const numericValue = (value: unknown, fallback = '') => typeof value === 'number' && Number.isFinite(value) ? String(value) : fallback
        setDatasetValue(`release:${restorableDraft.dataset_release_id}`)
        setRunName(restorableDraft.display_name)
        setSystemId(restorableDraft.system_id)
        if (restorableDraft.runtime_model_selection) {
          const generation = restorableDraft.runtime_model_selection.generation
          const embeddingSelection = restorableDraft.runtime_model_selection.embedding
          setModel(`${generation.provider_id}\u001f${generation.model}`)
          setEmbedding(`${embeddingSelection.provider_id}\u001f${embeddingSelection.model}`)
        } else {
          setModel('')
          setEmbedding('')
        }
        setQueryMode(typeof adapter.query_mode === 'string' ? adapter.query_mode : '')
        setMode(restorableDraft.mode)
        setCandidateK(numericValue(adapter.retrieval_candidate_k))
        setContextK(numericValue(adapter.final_context_k))
        setTokenBudget(numericValue(adapter.max_context_tokens))
        setQueryTimeoutSeconds(numericValue(adapter.query_timeout_seconds, '300'))
        setGenerateAnswer(typeof query.generate_answer === 'boolean' ? (query.generate_answer ? 'on' : 'off') : 'default')
        setSeed(String(restorableDraft.seed))
        setRepetitions(String(restorableDraft.repetitions))
        setDraft(restorableDraft)
        setMessage(t('product.wizard.draftRestored'))
      } else {
        const firstReadySystem = nextSystems.find((item) => item.readiness_current)
        if (firstReadySystem) setSystemId(firstReadySystem.system_id)
        setModel(nextModels[0]?.value ?? '')
        setEmbedding(nextEmbeddings[0]?.value ?? '')
        if (restorableCandidates.length) setMessage(t('product.wizard.draftUnavailable'))
      }
    }).catch((cause) => setError(cause instanceof Error ? cause.message : String(cause)))
    return () => { cancelled = true }
  }, [])

  const selectedReleaseId = datasetValue.startsWith('release:') ? datasetValue.slice('release:'.length) : null
  const selectedRelease = formalDatasets.releases.find((item) => item.release_id === selectedReleaseId)
  const system = systems.find((item) => item.system_id === systemId && item.readiness_current)
  const profile = profiles.find((item) => item.profile_id === system?.profile_id && item.profile_version === system?.profile_version)
  const queryModes = profile?.query_modes ?? []
  const queryTimeoutMinimum = profile?.query_timeout_min_seconds ?? null
  const validDataset = Boolean(selectedRelease?.runnable)
  const selectedModel = modelChoices.find((item) => item.value === model)
  const selectedEmbedding = embeddingChoices.find((item) => item.value === embedding)
  const directServiceMode = system?.connection_mode === 'direct_service'

  const clearPreview = () => {
    if (previewBusy || runBusy) return
    previewRequest.current += 1
    setPreview(null)
    setMessage('')
    setError('')
  }
  const buildDraft = (): EvaluationDraftRequest | null => {
    if (!validDataset || !system || !profile) return null
    if (!directServiceMode && (!selectedModel || !selectedEmbedding)) throw new Error(t('product.wizard.modelsRequired'))
    const parseInteger = (value: string, minimum: number, label: string): number | undefined => {
      if (!value.trim()) return undefined
      const parsed = Number(value)
      if (!Number.isInteger(parsed) || parsed < minimum) throw new Error(t('product.wizard.invalidInteger', { label, minimum }))
      return parsed
    }
    const candidate = mode === 'advanced' ? parseInteger(candidateK, 1, t('product.wizard.candidateK')) : undefined
    const context = mode === 'advanced' ? parseInteger(contextK, 1, t('product.wizard.contextK')) : undefined
    const tokens = mode === 'advanced' ? parseInteger(tokenBudget, 1, t('product.wizard.tokenBudget')) : undefined
    // Timeout support and its lower bound are declared by the selected
    // immutable profile; the WebUI never branches on a concrete RAG name.
    const queryTimeout = queryTimeoutMinimum !== null
      ? parseInteger(queryTimeoutSeconds || '0', queryTimeoutMinimum, t('product.wizard.queryTimeout'))
      : undefined
    const selectedSeed = mode === 'advanced' ? parseInteger(seed, 0, t('product.wizard.seed')) ?? 0 : 0
    const selectedRepetitions = mode === 'advanced' ? parseInteger(repetitions, 1, t('product.wizard.repetitions')) ?? 1 : 1
    const retrieval = {
      ...(candidate === undefined ? {} : { retrieval_candidate_k: candidate }),
      ...(context === undefined ? {} : { final_context_k: context }),
      ...(tokens === undefined ? {} : { max_context_tokens: tokens }),
    }
    const queryOverrides: Record<string, unknown> = {
      ...retrieval,
      ...(mode === 'advanced' && generateAnswer !== 'default' ? { generate_answer: generateAnswer === 'on' } : {}),
    }
    return {
      ...(draft?.draft_id ? { draft_id: draft.draft_id } : {}),
      mode,
      dataset_release_id: selectedRelease!.release_id,
      system_id: system.system_id,
      profile_id: profile.profile_id,
      profile_version: profile.profile_version,
      // Empty intentionally delegates to the API's frozen, readable default
      // (system + creation time + short Run ID).  A person can provide an
      // explicit title without it becoming a scoring/configuration setting.
      display_name: runName.trim(),
      ...(directServiceMode ? {} : {
        generation_provider_id: selectedModel!.provider_id,
        generation_model: selectedModel!.model,
        embedding_provider_id: selectedEmbedding!.provider_id,
        embedding_model: selectedEmbedding!.model,
      }),
      adapter_overrides: {
        ...(queryMode ? { query_mode: queryMode } : {}),
        ...retrieval,
        ...(queryTimeout === undefined ? {} : { query_timeout_seconds: queryTimeout }),
      },
      query_overrides: queryOverrides,
      metric_overrides: {},
      case_ids: null,
      seed: selectedSeed,
      repetitions: selectedRepetitions,
    }
  }
  const previewSpec = async () => {
    if (previewBusy || runBusy) return
    const request = ++previewRequest.current
    setPreviewBusy(true)
    setMessage('')
    setError('')
    try {
      const value = buildDraft()
      if (!value) return
      let saved: EvaluationDraft
      try {
        saved = await api.saveEvaluationDraft(value)
      } catch (cause) {
        const detail = cause instanceof Error ? cause.message : String(cause)
        if (!value.draft_id || !detail.includes('already finalized')) throw cause
        saved = await api.saveEvaluationDraft({ ...value, draft_id: undefined })
      }
      if (request !== previewRequest.current) return
      setDraft(saved)
      const result = await api.previewEvaluationDraft(saved.draft_id || '')
      if (request !== previewRequest.current) return
      setPreview(result)
      setMessage(t('product.wizard.ready'))
      setError('')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
      setPreview(null)
    } finally {
      if (request === previewRequest.current) setPreviewBusy(false)
    }
  }
  const run = async () => {
    if (!draft?.draft_id || runBusy || previewBusy) return
    const usesRemoteModel = !directServiceMode && (selectedModel?.provider_kind === 'openai_compatible' || selectedEmbedding?.provider_kind === 'openai_compatible')
    if (usesRemoteModel && !window.confirm(t('product.wizard.remoteRunConfirm'))) return
    setRunBusy(true)
    try {
      await api.finalizeEvaluationDraft(draft.draft_id)
      rememberFinalizedEvaluationDraft(draft.draft_id)
      setMessage(t('product.wizard.queued'))
      setError('')
      onQueued()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) } finally { setRunBusy(false) }
  }

  return <>
    <PageHeader title={t('product.wizard.title')} />
    <ol className="wizard-steps"><li className={validDataset ? 'done' : ''}>{t('product.wizard.stepDataset')}</li><li className={system ? 'done' : ''}>{t('product.wizard.stepSystem')}</li><li className={preview ? 'done' : ''}>{t('product.wizard.stepReview')}</li><li>{t('product.wizard.stepRun')}</li></ol>
    <Surface className="wizard-form">
      <fieldset className="wizard-form__fieldset" disabled={previewBusy || runBusy} aria-busy={previewBusy || runBusy}>
      <div className="authoring-actions"><span className="field-note">{t('product.wizard.mode')}</span><SegmentedControl label={t('product.wizard.mode')} value={mode} onChange={(value) => { setMode(value); clearPreview() }} options={[{ value: 'basic', label: t('product.wizard.basicMode') }, { value: 'advanced', label: t('product.wizard.advancedMode') }]} /></div>
      <div className="authoring-grid">
        <label><span>{t('product.wizard.runName')}</span><input value={runName} maxLength={160} placeholder={t('product.wizard.runNamePlaceholder')} onChange={(event) => { setRunName(event.target.value); clearPreview() }} /><small className="field-note">{t('product.wizard.runNameHint')}</small></label>
        <label><span>{t('product.wizard.dataset')}</span><select value={datasetValue} onChange={(event) => { setDatasetValue(event.target.value); clearPreview() }}><option value="">{t('product.wizard.selectDataset')}</option>{formalDatasets.releases.map((item) => <option value={`release:${item.release_id}`} disabled={!item.runnable} key={item.release_id}>{item.name}{item.name === item.version ? '' : ` · ${item.version}`} · {t('product.datasets.caseCount', { count: item.case_count })}{item.runnable ? '' : ` · ${t('product.wizard.datasetUnavailable')}`}</option>)}</select>{selectedRelease && !selectedRelease.runnable && <small className="field-note">{t('product.wizard.datasetUnavailableReason', { reason: selectedRelease.runtime_reason || t('product.wizard.datasetUnavailable') })}</small>}{selectedRelease?.runnable && <small className="field-note">{t('product.wizard.formalDatasetNote')}</small>}</label>
        <label><span>{t('product.wizard.system')}</span><select value={systemId} onChange={(event) => { setSystemId(event.target.value); setQueryMode(''); clearPreview() }}><option value="">{t('product.wizard.selectSystem')}</option>{systems.map((item) => { const unavailableKey = productSystemUnavailabilityMessageKey(item); return <option value={item.system_id} key={item.system_id} disabled={unavailableKey !== null}>{item.display_name}{unavailableKey ? ` · ${t(unavailableKey)}` : ''}</option> })}</select></label>
        <label><span>{t('product.wizard.model')}</span><select value={directServiceMode ? 'service-owned' : model} onChange={(event) => { setModel(event.target.value); clearPreview() }} disabled={directServiceMode || !modelChoices.length}>{directServiceMode ? <option value="service-owned">{t('product.wizard.serviceManagedUnverified')}</option> : <><option value="">{modelChoices.length ? t('product.wizard.selectModel') : t('product.wizard.detectModelsFirst')}</option>{modelChoices.map((item) => <option value={item.value} key={item.value}>{item.label}</option>)}</>}</select><small className="field-note">{directServiceMode ? t('product.wizard.directModelBoundary') : t('product.wizard.modelSource')}</small></label>
        <label><span>{t('product.wizard.embedding')}</span><select value={directServiceMode ? 'service-owned' : embedding} onChange={(event) => { setEmbedding(event.target.value); clearPreview() }} disabled={directServiceMode || !embeddingChoices.length}>{directServiceMode ? <option value="service-owned">{t('product.wizard.serviceManagedUnverified')}</option> : <><option value="">{embeddingChoices.length ? t('product.wizard.selectEmbedding') : t('product.wizard.detectModelsFirst')}</option>{embeddingChoices.map((item) => <option value={item.value} key={item.value}>{item.label}</option>)}</>}</select><small className="field-note">{directServiceMode ? t('product.wizard.directEmbeddingBoundary') : t('product.wizard.embeddingSource')}</small></label>
        <label><span>{t('product.wizard.queryMode')}</span><select value={queryMode} onChange={(event) => { setQueryMode(event.target.value); clearPreview() }}><option value="">{t('product.wizard.queryModeDefault')}</option>{queryModes.map((item) => <option value={item} key={item}>{t(`product.wizard.queryMode.${item}` as MessageKey)}</option>)}</select><small className="field-note">{t('product.wizard.queryModeHelp')}</small></label>
      </div>
      {mode === 'advanced' && <DisclosureSection title={t('product.wizard.advancedConfig')} open><p className="field-note">{t('product.wizard.advancedHelp')}</p><div className="authoring-grid">
        <label><span>{t('product.wizard.candidateK')}</span><select value={candidateK} onChange={(event) => { setCandidateK(event.target.value); clearPreview() }}><option value="">{t('product.wizard.useSystemDefault')}</option>{[10, 20, 40, 80].map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
        <label><span>{t('product.wizard.contextK')}</span><select value={contextK} onChange={(event) => { setContextK(event.target.value); clearPreview() }}><option value="">{t('product.wizard.useSystemDefault')}</option>{[1, 3, 5, 8, 10].map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
        <label><span>{t('product.wizard.tokenBudget')}</span><select value={tokenBudget} onChange={(event) => { setTokenBudget(event.target.value); clearPreview() }}><option value="">{t('product.wizard.useSystemDefault')}</option>{[2048, 4096, 8192, 12000, 16384].map((value) => <option value={value} key={value}>{value.toLocaleString()}</option>)}</select></label>
        <label><span>{t('product.wizard.metricRange')}</span><select value="native-v2" disabled><option value="native-v2">{t('product.wizard.metricBalanced')}</option></select></label>
        {queryTimeoutMinimum !== null && <label><span>{t('product.wizard.queryTimeout')}</span><input type="number" min={queryTimeoutMinimum} step={queryTimeoutMinimum} inputMode="numeric" value={queryTimeoutSeconds} onChange={(event) => { setQueryTimeoutSeconds(event.target.value); clearPreview() }} /><small className="field-note">{t('product.wizard.queryTimeoutHelp')}</small></label>}
        <label><span>{t('product.wizard.answerGeneration')}</span><select value={generateAnswer} onChange={(event) => { setGenerateAnswer(event.target.value); clearPreview() }}><option value="default">{t('product.wizard.useSystemDefault')}</option><option value="on">{t('product.wizard.answerGenerationOn')}</option><option value="off">{t('product.wizard.answerGenerationOff')}</option></select></label>
        <label><span>{t('product.wizard.repetitions')}</span><select value={repetitions} onChange={(event) => { setRepetitions(event.target.value); clearPreview() }}>{[1, 3, 5, 10].map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
        <label><span>{t('product.wizard.seed')}</span><input inputMode="numeric" value={seed} onChange={(event) => { setSeed(event.target.value); clearPreview() }} /><small className="field-note">{t('product.wizard.seedHelp')}</small></label>
      </div></DisclosureSection>}
      {directServiceMode && <p className="field-note">{t('product.wizard.directProvenanceBoundary')}</p>}
      <div className="authoring-actions"><Button onClick={() => void previewSpec()} disabled={previewBusy || runBusy || !validDataset || !system || (!directServiceMode && (!selectedModel || !selectedEmbedding))}>{previewBusy ? t('product.wizard.preparingPreview') : t('product.wizard.review')}</Button><Button variant="primary" onClick={() => void run()} disabled={runBusy || previewBusy || !preview}>{runBusy ? t('product.wizard.queueing') : t('product.wizard.run')} {!runBusy && <Play size={16} />}</Button></div>
      {(previewBusy || runBusy || preview) && <section className="evaluation-frozen-summary" role="status"><ShieldCheck size={17} /><div><b>{t('product.wizard.frozenSummaryTitle')}</b><small>{selectedRelease?.name ?? t('common.none')} · {system?.display_name ?? t('common.none')} · {directServiceMode ? t('product.wizard.serviceManagedUnverified') : `${selectedModel?.label ?? t('common.none')} · ${selectedEmbedding?.label ?? t('common.none')}`}</small></div></section>}
      </fieldset>
    </Surface>
    {message && <p className="product-message"><CheckCircle2 size={15} /> {message}</p>}
    {error && <ErrorBanner message={error} />}
    {preview && <DisclosureSection title={t('product.wizard.canonicalSpec')}><pre className="canonical-spec">{JSON.stringify(preview, null, 2)}</pre></DisclosureSection>}
  </>
}
