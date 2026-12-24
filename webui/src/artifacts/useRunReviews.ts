import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import type { CaseReviewOverlay, RunArtifactCaseV2, RunReviewSummary } from '../types'
import { reviewForCase } from './presentation'

const pollIntervalMs = 1500
const key = (item: { repetition: number; case_id: string }) => `${item.repetition}:${item.case_id}`

interface Snapshot {
  revision: string
  refresh: number
  mutation: number
  summary: RunReviewSummary
  digests: Map<string, string>
}

function checkedDigests(runId: string, summary: RunReviewSummary) {
  if (summary.schema_version !== 'run-review-summary/3' || summary.run_id !== runId) {
    throw new Error('Review summary does not match the selected Run')
  }
  // The two axes describe exactly the same immutable cases. Never use a
  // newer review revision as evidence that a decision belongs to this case.
  const digests = new Map<string, string>()
  for (const row of summary.correctness.cases) {
    if (!row.artifact_case_digest || digests.has(key(row))) throw new Error('Invalid review identity')
    digests.set(key(row), row.artifact_case_digest)
  }
  const remaining = new Set(digests.keys())
  for (const row of summary.answer_support.cases) {
    if (!remaining.delete(key(row)) || digests.get(key(row)) !== row.artifact_case_digest) {
      throw new Error('Support and correctness use different cases')
    }
  }
  if (remaining.size) throw new Error('Missing support cases')
  return digests
}

/** An omitted case selects the aggregate page. A null case means that a new
 * selection is loading and its immutable digest is not available yet.
 */
export function useRunReviews(runId: string, refresh: number, current?: RunArtifactCaseV2 | null) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
  const cache = useRef<Snapshot | null>(null)
  const [loaded, setLoaded] = useState<CaseReviewOverlay | null>(null)
  const [summaryFailed, setSummaryFailed] = useState(false)
  const [overlayFailed, setOverlayFailed] = useState(false)
  const [mutation, setMutation] = useState(0)

  useEffect(() => {
    if (!runId || current === null) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: number
    let overlayRevision: string | undefined

    const read = async () => {
      // Capture the token *before* reading data. A commit during a long scan
      // must cause another refresh, even if the entire batch finishes then.
      const progress = await api.reviewProgress(runId, signal)
      if (signal.aborted) return
      const revision = progress.revision
      if (progress.run_id !== runId || typeof revision !== 'string' || !revision) {
        throw new Error('Invalid review progress')
      }

      if (current && overlayRevision !== revision) {
        try {
          const result = await api.caseReviews(runId, current.case_id, current.repetition, signal)
          if (signal.aborted) return
          const next = reviewForCase(runId, current, result)
          if (!next) throw new Error('Review does not match the selected case')
          setLoaded(next)
          setOverlayFailed(false)
          overlayRevision = revision
        } catch {
          if (signal.aborted) return
          overlayRevision = undefined
          setLoaded(null)
          setOverlayFailed(true)
        }
      }

      const cached = cache.current
      if (!cached || cached.summary.run_id !== runId || cached.revision !== revision ||
          cached.refresh !== refresh || cached.mutation !== mutation ||
          (current && cached.digests.get(key(current)) !== current.case_digest)) {
        const summary = await api.runReviewSummary(runId, signal)
        if (signal.aborted) return
        const digests = checkedDigests(runId, summary)
        if (current && digests.get(key(current)) !== current.case_digest) {
          throw new Error('Review summary does not match the selected case')
        }
        const next = { summary, digests, revision, refresh, mutation }
        cache.current = next
        setSnapshot(next)
      }
      setSummaryFailed(false)
    }

    const poll = async () => {
      try {
        await read()
      } catch {
        if (!signal.aborted) setSummaryFailed(true)
      } finally {
        // No overlapping scans or out-of-order reads within a selection.
        if (!signal.aborted) timer = window.setTimeout(poll, pollIntervalMs)
      }
    }
    void poll()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [runId, current, refresh, mutation])

  const matches = snapshot?.summary.run_id === runId &&
    (!current || snapshot.digests.get(key(current)) === current.case_digest)
  return {
    summary: matches ? snapshot.summary : null,
    overlay: current ? reviewForCase(runId, current, loaded) : null,
    summaryFailed,
    overlayFailed,
    reload: () => setMutation(value => value + 1),
  }
}
