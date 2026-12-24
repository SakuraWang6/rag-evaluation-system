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

function mergeRuns(current: RunRecordViewV2[], incoming: RunRecordViewV2[]) {
  const runs = new Map(current.map(run => [run.run_id, run]))
  for (const run of incoming) {
    const previous = runs.get(run.run_id)
    if (previous?.completed_at && !run.completed_at) continue
    runs.set(run.run_id, run)
  }
  return [...runs.values()].sort((a, b) => b.created_at.localeCompare(a.created_at))
}

/** Run reads have a separate lifetime: a Job can finish before its Run request returns. */
function useJobRuns(jobs: JobRecord[], runs: RunRecordViewV2[], addRuns: (rows: RunRecordViewV2[]) => void) {
  const previous = useRef(new Map<string, string | null>())
  const pending = useRef(new Map<string, () => void>())
  const [errors, setErrors] = useState(new Map<string, string>())
  useEffect(() => () => {
    for (const cancel of pending.current.values()) cancel()
    pending.current.clear()
    previous.current.clear()
  }, [])
  useEffect(() => {
    const active = new Map<string, string | null>()
    const known = new Map(runs.map(run => [run.run_id, run]))
    for (const job of jobs) {
      const live = isActiveJob(job)
      if (live) active.set(job.job_id, job.run_id)
      const id = job.run_id
      if (!id) continue
      const assigned = live && !known.has(id) && previous.current.get(job.job_id) !== id
      const finished = !live && previous.current.has(job.job_id) && !known.get(id)?.completed_at
      if (!assigned && !finished) continue
      pending.current.get(id)?.()
      let timer: number
      let cancelled = false
      pending.current.set(id, () => { cancelled = true; window.clearTimeout(timer) })
      const read = async () => {
        try {
          const run = await api.run(id)
          if (cancelled) return
          pending.current.delete(id)
          addRuns([run])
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
  }, [jobs, runs, addRuns])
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

export function useRunHistory() {
  const { items: runs, add: addRuns, refresh: refreshRuns, next: nextRuns } = useHistoryPages(api.runs, mergeRuns)
  const { items: jobs, add: addJobs, refresh: refreshJobs, next: nextJobs } = useHistoryPages(api.jobs, mergeJobs)
  const [pollError, setPollError] = useState('')
  const { watchJob, runError } = useJobRuns(jobs, runs, addRuns)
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
  return { jobs, runs, updateJob, addRuns, nextJobs, nextRuns, runCount, pollError: pollError || runError, refreshHistory }
}

/** Do not let the case page replace a valid link while its history page is still unloaded. */
export function useLinkedRun(id: string | null, refresh: number, addRuns: (runs: RunRecordViewV2[]) => void) {
  const [failure, setFailure] = useState<{ id: string; refresh: number; message: string }>()
  useEffect(() => {
    if (!id) return
    let cancelled = false
    void api.run(id).then(run => {
      if (run.run_id !== id) throw new Error('Run does not match the requested ID')
      if (!cancelled) addRuns([run])
    }).catch(cause => {
      if (cancelled) return
      // Only a confirmed missing Run may use the existing case-page fallback.
      const missing = cause instanceof ApiRequestError && cause.status === 404
      setFailure({ id, refresh, message: missing ? '' : cause instanceof Error ? cause.message : String(cause) })
    })
    return () => { cancelled = true }
  }, [id, refresh, addRuns])
  if (!id) return { pending: false, error: '' }
  if (failure?.id === id && failure.refresh === refresh) return { pending: false, error: failure.message }
  return { pending: true, error: '' }
}
