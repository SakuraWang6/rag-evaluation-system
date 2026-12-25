import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiRequestError, type HistoryPage } from './api'
import type { JobRecord, RunRecordViewV2 } from './types'

const pollInterval = 3000

export function isActiveJob(job: JobRecord) {
  return ['queued', 'running', 'cancelling'].includes(job.status)
}

function mergeJobs(current: JobRecord[], incoming: JobRecord[]) {
  const jobs = new Map(current.map(job => [job.job_id, job]))
  for (const job of incoming) {
    const previous = jobs.get(job.job_id)
    if (previous && !isActiveJob(previous) && isActiveJob(job)) continue
    if (!previous || previous.updated_at <= job.updated_at) jobs.set(job.job_id, job)
  }
  return [...jobs.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at))
}

type RunSnapshot = RunRecordViewV2 & { nameVersion: number }
type LoadRun = (id: string, isCancelled: () => boolean) => Promise<void>

function mergeRuns(current: RunSnapshot[], incoming: RunSnapshot[]) {
  const runs = new Map(current.map(run => [run.run_id, run]))
  for (const run of incoming) {
    const previous = runs.get(run.run_id)
    const record = previous?.completed_at && !run.completed_at ? previous : run
    const presentation = previous && previous.nameVersion > run.nameVersion ? previous : run
    runs.set(run.run_id, record === presentation ? record : {
      ...record,
      display_name: presentation.display_name,
      display_name_source: presentation.display_name_source,
      nameVersion: presentation.nameVersion,
    })
  }
  return [...runs.values()].sort((a, b) => b.created_at.localeCompare(a.created_at))
}

/** Run reads have a separate lifetime: a Job can finish before its Run request returns. */
function useJobRuns(jobs: JobRecord[], runs: RunRecordViewV2[], loadRun: LoadRun) {
  const previous = useRef(new Map<string, string | null>())
  const pending = useRef(new Map<string, () => void>())
  const terminalReads = useRef(new Set<string>())
  const [errors, setErrors] = useState(new Map<string, string>())
  useEffect(() => () => {
    for (const cancel of pending.current.values()) cancel()
    pending.current.clear()
    previous.current.clear()
    terminalReads.current.clear()
  }, [])
  useEffect(() => {
    const active = new Map<string, string | null>()
    const known = new Map(runs.map(run => [run.run_id, run]))
    for (const job of jobs) {
      const live = isActiveJob(job)
      if (live) active.set(job.job_id, job.run_id)
      const id = job.run_id
      if (!id) continue
      const run = known.get(id)
      const assigned = live && !run && previous.current.get(job.job_id) !== id
      // The first history pages can straddle completion. Repair a stale row
      // once, without fetching an unseen Run for every historical Job.
      const finished = !live && !terminalReads.current.has(id) && (run
        ? run.state === 'pending' || run.state === 'running'
        : previous.current.has(job.job_id))
      if (!assigned && !finished) continue
      if (finished) terminalReads.current.add(id)
      pending.current.get(id)?.()
      let timer: number
      let cancelled = false
      pending.current.set(id, () => { cancelled = true; window.clearTimeout(timer) })
      const read = async () => {
        try {
          await loadRun(id, () => cancelled)
          if (cancelled) return
          pending.current.delete(id)
          setErrors(current => {
            const next = new Map(current)
            next.delete(id)
            return next
          })
        } catch (cause) {
          if (cancelled) return
          const message = cause instanceof Error ? cause.message : String(cause)
          setErrors(current => new Map(current).set(id, message))
          timer = window.setTimeout(read, pollInterval)
        }
      }
      void read()
    }
    previous.current = active
  }, [jobs, runs, loadRun])
  // A fast job can already be terminal in the enqueue response.
  const watchJob = (job: JobRecord) => {
    if (!previous.current.has(job.job_id)) previous.current.set(job.job_id, null)
  }
  return { watchJob, runError: [...errors.values()].join(' · ') }
}

function useHistoryPages<T>(
  read: (cursor?: string) => Promise<HistoryPage<T>>,
  merge: (current: T[], incoming: T[]) => T[],
) {
  const [items, setItems] = useState<T[]>([])
  const [cursor, setCursor] = useState<string | null>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const add = useCallback((incoming: T[]) => setItems(current => merge(current, incoming)), [merge])
  const refresh = useCallback(async () => {
    const page = await read()
    add(page.items)
    setCursor(current => current === undefined ? page.next_cursor : current)
  }, [add, read])
  const more = async () => {
    if (!cursor || busy) return
    setBusy(true)
    setError('')
    try {
      const page = await read(cursor)
      add(page.items)
      setCursor(page.next_cursor)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setBusy(false)
    }
  }
  return { items, add, refresh, next: cursor ? { more, busy, error } : null }
}

function useRunRecords() {
  // Only a rename returns the append-only revision history. Capture the known
  // revisions when a read starts so a late page cannot undo a later save.
  const nameVersions = useRef<ReadonlyMap<string, number>>(new Map())
  const readRuns = useCallback(async (cursor?: string) => {
    const versions = nameVersions.current
    const page = await api.runs(cursor)
    return { ...page, items: page.items.map(run => ({ ...run, nameVersion: versions.get(run.run_id) ?? 0 })) }
  }, [])
  const { items: runs, add: addSnapshots, refresh: refreshRuns, next: nextRuns } = useHistoryPages(readRuns, mergeRuns)
  const loadRun: LoadRun = useCallback(async (id, isCancelled) => {
    const nameVersion = nameVersions.current.get(id) ?? 0
    const run = await api.run(id)
    if (run.run_id !== id) throw new Error('Run does not match the requested ID')
    if (!isCancelled()) addSnapshots([{ ...run, nameVersion }])
  }, [addSnapshots])
  const updateRunName = (run: RunRecordViewV2, nameVersion: number) => {
    if (nameVersion < (nameVersions.current.get(run.run_id) ?? 0)) return
    nameVersions.current = new Map(nameVersions.current).set(run.run_id, nameVersion)
    addSnapshots([{ ...run, nameVersion }])
  }
  return { runs, loadRun, updateRunName, refreshRuns, nextRuns }
}

export function useRunHistory() {
  const { runs, loadRun, updateRunName, refreshRuns, nextRuns } = useRunRecords()
  const { items: jobs, add: addJobs, refresh: refreshJobs, next: nextJobs } = useHistoryPages(api.jobs, mergeJobs)
  const [pollError, setPollError] = useState('')
  const { watchJob, runError } = useJobRuns(jobs, runs, loadRun)
  const refreshHistory = useCallback(async () => {
    const results = await Promise.allSettled([
      refreshRuns(), refreshJobs(), api.activeJobs().then(addJobs),
    ])
    const failure = results.find(result => result.status === 'rejected')
    if (failure) throw failure.reason
  }, [addJobs, refreshJobs, refreshRuns])

  useEffect(() => {
    const active = jobs.filter(isActiveJob)
    if (!active.length) return
    let cancelled = false
    let timer = window.setTimeout(poll, pollInterval)
    async function poll() {
      try {
        const live = await api.activeJobs()
        if (cancelled) return
        const ids = new Set(live.map(job => job.job_id))
        const missing = active.filter(job => !ids.has(job.job_id))
        const changed = await Promise.allSettled(missing.map(job => api.job(job.job_id)))
        if (cancelled) return
        addJobs([...live, ...changed.flatMap(result => result.status === 'fulfilled' ? [result.value] : [])])
        const failure = changed.find(result => result.status === 'rejected')
        setPollError(failure ? String(failure.reason) : '')
      } catch (cause) {
        if (cancelled) return
        setPollError(cause instanceof Error ? cause.message : String(cause))
        timer = window.setTimeout(poll, pollInterval)
      }
    }
    return () => { cancelled = true; window.clearTimeout(timer) }
  }, [jobs, addJobs])

  const runCount = nextRuns ? `${runs.length}+` : runs.length
  const updateJob = (job: JobRecord) => {
    watchJob(job)
    addJobs([job])
  }
  return { jobs, runs, updateJob, loadRun, updateRunName, nextJobs, nextRuns, runCount, pollError: pollError || runError, refreshHistory }
}

/** Do not let the case page replace a valid link while its history page is still unloaded. */
export function useLinkedRun(id: string | null, refresh: number, loadRun: LoadRun) {
  const [failure, setFailure] = useState<{ id: string; refresh: number; message: string }>()
  useEffect(() => {
    if (!id) return
    let cancelled = false
    void loadRun(id, () => cancelled).catch(cause => {
      if (cancelled) return
      // Only a confirmed missing Run may use the existing case-page fallback.
      const missing = cause instanceof ApiRequestError && cause.status === 404
      setFailure({ id, refresh, message: missing ? '' : cause instanceof Error ? cause.message : String(cause) })
    })
    return () => { cancelled = true }
  }, [id, refresh, loadRun])
  if (!id) return { pending: false, error: '' }
  if (failure?.id === id && failure.refresh === refresh) return { pending: false, error: failure.message }
  return { pending: true, error: '' }
}
