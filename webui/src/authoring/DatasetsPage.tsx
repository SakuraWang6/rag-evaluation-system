import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from 'react'
import {
  Archive,
  BrainCircuit,
  CheckCircle2,
  ChevronRight,
  CircleAlert,
  Eye,
  FileText,
  ListTree,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  Sparkles,
  Trash2,
  Upload,
  WandSparkles,
} from 'lucide-react'
import { api } from '../api'
import {
  authoringJobProgressLabel,
  isAuthoringJobActive,
  type AuthoringBackgroundJob,
  type AuthoringJobKind,
  type AuthoringJobLists,
  type AuthoringJobSnapshots,
} from './background'
import {
  canSubmitAuthoringReview,
  defaultAuthoringReleaseName,
  generationJobProgress,
  visibleDiscoveryJob,
  visibleGenerationJob,
} from './generation'
import {
  authoringAdmissionReasonMessageKey,
  authoringTargetRationaleMessageKey,
  buildHumanVerifiedDecision,
  canonicalAnswerEditorText,
  generationEligibleTargets,
  matchingAuthoringTargets,
  qualityJobProgress,
  requiredQualityDimensions,
  resolutionForAnswerKind,
  resolutionWithEditedCanonical,
  selectedTargetInWindow,
  visibleTargetWindow,
  type AlternativeReviewDraft,
} from './review'
import type {
  AuthoringAnalysisJob,
  AuthoringCandidate,
  AuthoringDataset,
  AuthoringDiscoveryJob,
  AuthoringGenerationJob,
  AuthoringQualityJob,
  AuthoringResolution,
  AuthoringTarget,
  AuthoringTargetPreview,
  AuthoringTargetReassessment,
  CandidateQualityAssessment,
  FormalCaseContent,
  FormalCaseListItem,
  FormalDatasetsResponse,
  FormalDocumentView,
  FormalReleaseCaseIndexResponse,
  QualityDimension,
} from '../types'
import { FormalDocumentViewer, type EvidenceHighlightGroup } from '../documents/FormalDocumentViewer'
import { useLocale } from '../i18n/context'
import { setNavigationGuard } from '../navigationGuard'
import type { MessageKey } from '../i18n'
import { ErrorBanner } from '../components/feedback'
import { Button, DisclosureSection, Modal, SegmentedControl, StatusBadge } from '../components/primitives'
import { PageHeader } from '../components/AppShell'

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
    try {
      if (await workspaceHasActiveJob(workspace)) {
        setError(t('product.datasets.activeJobMutationBlocked'))
        return
      }
      const prompt = workspace.formal_release_ids?.length
        ? 'product.datasets.deletePublishedConfirm'
        : 'product.datasets.deleteConfirm'
      if (!window.confirm(t(prompt, { name: workspace.source.original_filename }))) return
      await api.deleteAuthoringDataset(workspace.authoring_dataset_id)
      authoringWorkspaceSnapshots.delete(workspace.authoring_dataset_id)
      setMessage(t('product.datasets.deleted'))
      await refreshAuthoring()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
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
        {(workspace.state === 'formal_released' || resumableStates.has(workspace.state)) && <Button variant="quiet" onClick={() => void archiveWorkspace(workspace)} disabled={workspaceBusyId === workspace.authoring_dataset_id || activities.length > 0 || reconciling}><Archive size={14} />{t('product.datasets.archive')}</Button>}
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
