import { useCallback, useEffect, useEffectEvent, useMemo, useRef, useState } from 'react'
import { api } from '../api'
import type {
  AuthoringAnalysisJob,
  AuthoringDataset,
  AuthoringDiscoveryJob,
  AuthoringGenerationJob,
  AuthoringQualityJob,
} from '../types'

export type AuthoringJobKind = 'analysis' | 'discovery' | 'generation' | 'quality'
export type AuthoringBackgroundJob = AuthoringAnalysisJob | AuthoringDiscoveryJob | AuthoringGenerationJob | AuthoringQualityJob
export type AuthoringJobSnapshot = {
  analysis?: AuthoringAnalysisJob | null
  discovery?: AuthoringDiscoveryJob | null
  generation?: AuthoringGenerationJob | null
  quality?: AuthoringQualityJob | null
}
export type AuthoringJobSnapshots = Record<string, AuthoringJobSnapshot>
export type AuthoringJobLists = {
  analysis?: AuthoringAnalysisJob[]
  discovery?: AuthoringDiscoveryJob[]
  generation?: AuthoringGenerationJob[]
  quality?: AuthoringQualityJob[]
}

const activeStates = new Set(['queued', 'running'])
const terminalWorkspaceStates = new Set(['registered', 'formal_released', 'archived', 'deleted'])

export function isAuthoringJobActive(job: AuthoringBackgroundJob | null | undefined): boolean {
  return Boolean(job && activeStates.has(job.state))
}

/**
 * A page-load recovery scan is deliberately finite and state-aware. It is not
 * the old 4 x every-workspace polling loop: uploaded workspaces can only be
 * parsing, while later workspaces need a one-time check only for stages that
 * can be restarted from their current state. Failed/interrupted workspaces are
 * the deliberate exception because their interrupted stage is not knowable
 * from the workspace state alone.
 */
export function authoringRecoveryKinds(state: string): AuthoringJobKind[] {
  if (terminalWorkspaceStates.has(state)) return []
  if (state === 'uploaded') return ['analysis']
  if (state === 'analyzed') return ['discovery']
  if (['failed', 'interrupted'].includes(state)) return ['analysis', 'discovery', 'generation', 'quality']
  if (['targets_ready', 'candidates_ready', 'review_required', 'approved', 'blocked', 'exported'].includes(state)) {
    return ['discovery', 'generation', 'quality']
  }
  return []
}

export function visibleAuthoringJob<T extends AuthoringBackgroundJob>(jobs: T[]): T | null {
  return jobs.find(isAuthoringJobActive) ?? jobs[0] ?? null
}

interface WorkspacePoll<T extends AuthoringBackgroundJob> {
  job: T | null
  read: (datasetId: string) => Promise<T[]>
  intervalMs: number
  immediate?: boolean
  onResult: (job: T) => void
  onError: (message: string) => void
}

export function useWorkspaceJobPoll<T extends AuthoringBackgroundJob>({
  job, read, intervalMs, immediate, onResult, onError,
}: WorkspacePoll<T>) {
  const current = useEffectEvent(() => job)
  const apply = useEffectEvent(onResult)
  const report = useEffectEvent(onError)
  const datasetId = job?.authoring_dataset_id
  const active = isAuthoringJobActive(job)
  useEffect(() => {
    if (!datasetId || !active) return
    let cancelled = false
    let inFlight = false
    const poll = async () => {
      if (inFlight) return
      inFlight = true
      // Cancellation and retry can both reuse an ID and even the same state.
      const before = current()
      try {
        const jobs = await read(datasetId)
        const next = jobs.find(item => item.job_id === before?.job_id)
        if (next && !cancelled && current() === before) apply(next)
      } catch (cause) {
        if (!cancelled && current() === before) report(cause instanceof Error ? cause.message : String(cause))
      } finally {
        inFlight = false
      }
    }
    if (immediate) void poll()
    const timer = window.setInterval(() => { void poll() }, intervalMs)
    return () => { cancelled = true; window.clearInterval(timer) }
  }, [active, datasetId, job?.job_id, read, immediate, intervalMs])
  return active
}

export interface AuthoringPollTarget {
  datasetId: string
  kind: AuthoringJobKind
}

/** Only jobs already known to be live are eligible for recurring polling. */
export function authoringPollTargets(snapshots: AuthoringJobSnapshots, foregroundDatasetId: string | null = null): AuthoringPollTarget[] {
  const result: AuthoringPollTarget[] = []
  for (const [datasetId, snapshot] of Object.entries(snapshots)) {
    if (datasetId === foregroundDatasetId) continue
    for (const kind of ['analysis', 'discovery', 'generation', 'quality'] as const) {
      if (isAuthoringJobActive(snapshot[kind])) result.push({ datasetId, kind })
    }
  }
  return result.sort((left, right) => `${left.datasetId}:${left.kind}`.localeCompare(`${right.datasetId}:${right.kind}`))
}

export function authoringJobProgressLabel(job: AuthoringBackgroundJob): { completed: number; total: number | null; percent: number | null } {
  if ('items' in job) {
    const completed = job.items.filter((item) => ['succeeded', 'failed', 'cancelled'].includes(item.state)).length
    return { completed, total: job.items.length, percent: job.items.length ? Math.round((completed / job.items.length) * 100) : 0 }
  }
  if ('total_source_records' in job) {
    return {
      completed: job.target_count,
      total: job.total_source_records || null,
      percent: job.total_source_records ? Math.min(100, Math.round((job.model_source_records / job.total_source_records) * 100)) : null,
    }
  }
  return {
    completed: job.processed_records ?? 0,
    total: job.total_records ?? null,
    percent: job.progress_percent ?? null,
  }
}

function jobSignature(job: AuthoringBackgroundJob | null | undefined): string {
  return job ? JSON.stringify(job) : ''
}

function snapshotWithLists(current: AuthoringJobSnapshot, lists: AuthoringJobLists): AuthoringJobSnapshot {
  const next = { ...current }
  if (lists.analysis) next.analysis = visibleAuthoringJob(lists.analysis)
  if (lists.discovery) next.discovery = visibleAuthoringJob(lists.discovery)
  if (lists.generation) next.generation = visibleAuthoringJob(lists.generation)
  if (lists.quality) next.quality = visibleAuthoringJob(lists.quality)
  return next
}

function snapshotsEqual(left: AuthoringJobSnapshot, right: AuthoringJobSnapshot): boolean {
  return (['analysis', 'discovery', 'generation', 'quality'] as const)
    .every((kind) => jobSignature(left[kind]) === jobSignature(right[kind]))
}

type JobListRequest = Promise<AuthoringBackgroundJob[]>

function requestJobs(datasetId: string, kind: AuthoringJobKind): JobListRequest {
  if (kind === 'analysis') return api.authoringAnalysisJobs(datasetId)
  if (kind === 'discovery') return api.authoringDiscoveryJobs(datasetId)
  if (kind === 'generation') return api.authoringGenerationJobs(datasetId)
  return api.authoringQualityJobs(datasetId)
}

export function useAuthoringBackground(enabled: boolean) {
  const [datasets, setDatasets] = useState<AuthoringDataset[]>([])
  const [snapshots, setSnapshots] = useState<AuthoringJobSnapshots>({})
  const snapshotsRef = useRef<AuthoringJobSnapshots>({})
  const [catalogError, setCatalogError] = useState('')
  const scanned = useRef(new Set<string>())
  const inFlightJobs = useRef(new Map<string, JobListRequest>())
  const catalogInFlight = useRef<Promise<AuthoringDataset[]> | null>(null)
  const rediscoverRequested = useRef(false)
  const reconcileIds = useRef(new Set<string>())
  const [reconcilingDatasetIds, setReconcilingDatasetIds] = useState<string[]>([])
  const [reconcileVersion, setReconcileVersion] = useState(0)
  const foregroundDatasetIdRef = useRef<string | null>(null)
  const [foregroundDatasetId, setForegroundDatasetIdState] = useState<string | null>(null)

  const setForegroundDatasetId = useCallback((datasetId: string | null) => {
    foregroundDatasetIdRef.current = datasetId
    setForegroundDatasetIdState(datasetId)
  }, [])

  const markForReconciliation = useCallback((datasetId: string) => {
    if (reconcileIds.current.has(datasetId)) return
    reconcileIds.current.add(datasetId)
    setReconcilingDatasetIds([...reconcileIds.current].sort())
    setReconcileVersion((value) => value + 1)
  }, [])

  const observeJobLists = useCallback((datasetId: string, lists: AuthoringJobLists) => {
    const current = snapshotsRef.current
    const previous = current[datasetId] ?? {}
    const next = snapshotWithLists(previous, lists)
    let settled = false
    for (const kind of ['analysis', 'discovery', 'generation', 'quality'] as const) {
      if (!lists[kind]) continue
      // A foreground update supersedes an earlier catalog read for this kind.
      inFlightJobs.current.delete(`${datasetId}:${kind}`)
      if (isAuthoringJobActive(previous[kind]) && !isAuthoringJobActive(next[kind])) settled = true
    }
    if (settled) markForReconciliation(datasetId)
    if (snapshotsEqual(previous, next)) return
    const updated = { ...current, [datasetId]: next }
    snapshotsRef.current = updated
    setSnapshots(updated)
  }, [markForReconciliation])

  const refreshKinds = useCallback(async (datasetId: string, kinds: AuthoringJobKind[]) => {
    await Promise.allSettled(kinds.map(async (kind) => {
      const key = `${datasetId}:${kind}`
      const request = inFlightJobs.current.get(key) ?? requestJobs(datasetId, kind)
      inFlightJobs.current.set(key, request)
      try {
        const jobs = await request
        if (inFlightJobs.current.get(key) !== request) return
        observeJobLists(datasetId, { [kind]: jobs } as AuthoringJobLists)
      } finally {
        if (inFlightJobs.current.get(key) === request) inFlightJobs.current.delete(key)
      }
    }))
  }, [observeJobLists])

  const discoverJobs = useCallback((nextDatasets: AuthoringDataset[], force = false) => {
    for (const dataset of nextDatasets) {
      // The open authoring workspace owns its detailed polling. Catalog
      // refreshes still update its dataset record but do not launch a second
      // set of job requests for the same workspace.
      if (dataset.authoring_dataset_id === foregroundDatasetIdRef.current) continue
      const kinds = authoringRecoveryKinds(dataset.state).filter((kind) => {
        const key = `${dataset.authoring_dataset_id}:${dataset.state}:${kind}`
        if (!force && scanned.current.has(key)) return false
        scanned.current.add(key)
        return true
      })
      if (kinds.length) void refreshKinds(dataset.authoring_dataset_id, kinds)
    }
  }, [refreshKinds])

  const refreshCatalog = useCallback((rediscoverJobs = false) => {
    if (!enabled) return Promise.resolve([] as AuthoringDataset[])
    if (rediscoverJobs) rediscoverRequested.current = true
    if (catalogInFlight.current) return catalogInFlight.current
    const request = api.authoringDatasets()
      .then((value) => {
        setDatasets(value)
        setCatalogError('')
        const forceDiscovery = rediscoverRequested.current
        rediscoverRequested.current = false
        discoverJobs(value, forceDiscovery)
        return value
      })
      .catch((cause) => {
        setCatalogError(cause instanceof Error ? cause.message : String(cause))
        throw cause
      })
    catalogInFlight.current = request
    void request.finally(() => {
      if (catalogInFlight.current === request) catalogInFlight.current = null
    }).catch(() => undefined)
    return request
  }, [discoverJobs, enabled])

  useEffect(() => {
    if (!enabled) {
      setDatasets([])
      setSnapshots({})
      snapshotsRef.current = {}
      inFlightJobs.current.clear()
      reconcileIds.current.clear()
      setReconcilingDatasetIds([])
      scanned.current.clear()
      rediscoverRequested.current = false
      foregroundDatasetIdRef.current = null
      setForegroundDatasetIdState(null)
      return
    }
    void refreshCatalog().catch(() => undefined)
  }, [enabled, refreshCatalog])

  const allPollTargets = useMemo(() => authoringPollTargets(snapshots), [snapshots])
  const pollTargets = useMemo(
    () => authoringPollTargets(snapshots, foregroundDatasetId),
    [snapshots, foregroundDatasetId],
  )
  const pollKey = pollTargets.map((target) => `${target.datasetId}:${target.kind}`).join('|')
  useEffect(() => {
    if (!enabled || !pollKey) return
    const targets = pollKey.split('|').map((value) => {
      const separator = value.lastIndexOf(':')
      return { datasetId: value.slice(0, separator), kind: value.slice(separator + 1) as AuthoringJobKind }
    })
    let cancelled = false
    let timer = 0
    const poll = async () => {
      const grouped = new Map<string, AuthoringJobKind[]>()
      for (const target of targets) grouped.set(target.datasetId, [...(grouped.get(target.datasetId) ?? []), target.kind])
      await Promise.allSettled([...grouped].map(([datasetId, kinds]) => refreshKinds(datasetId, kinds)))
      if (!cancelled) timer = window.setTimeout(() => { void poll() }, 3000)
    }
    timer = window.setTimeout(() => { void poll() }, 1200)
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [enabled, pollKey, refreshKinds])

  // A completed job and its workspace update are separate requests from the
  // browser's point of view. Keep retrying the lightweight single-workspace
  // read until it succeeds, so a transient catalog failure cannot leave an
  // uploaded/zero-record row or re-enable parsing after the job completed.
  useEffect(() => {
    if (!enabled || reconcileIds.current.size === 0) return
    let cancelled = false
    let timer = 0
    const reconcile = async () => {
      const ids = [...reconcileIds.current]
      await Promise.allSettled(ids.map(async (datasetId) => {
        try {
          const dataset = await api.authoringDataset(datasetId)
          if (cancelled) return
          setDatasets((current) => {
            const found = current.some((item) => item.authoring_dataset_id === datasetId)
            return found
              ? current.map((item) => item.authoring_dataset_id === datasetId ? dataset : item)
              : [...current, dataset]
          })
          reconcileIds.current.delete(datasetId)
          setReconcilingDatasetIds([...reconcileIds.current].sort())
        } catch {
          // The next bounded retry handles temporary API starvation.
        }
      }))
      if (!cancelled && reconcileIds.current.size > 0) timer = window.setTimeout(() => { void reconcile() }, 3000)
    }
    void reconcile()
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [enabled, reconcileVersion])

  return {
    datasets,
    snapshots,
    reconcilingDatasetIds,
    catalogError,
    activeCount: allPollTargets.length + reconcilingDatasetIds.length,
    observeJobLists,
    refreshCatalog,
    setForegroundDatasetId,
  }
}
