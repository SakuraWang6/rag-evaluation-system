import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import type {
  CaseReviewOverlay, ReviewOutcome, RunArtifactCaseV2, RunReviewSummary, SemanticReviewBatchStatus,
} from '../types'
import { reviewForCase } from './presentation'

const pollIntervalMs = 1500

function version(batch: SemanticReviewBatchStatus, decision?: ReviewOutcome) {
  return JSON.stringify([
    batch, decision?.review_revision, decision?.effective_verdict, decision?.effective_source,
    decision?.unavailable_reason, decision?.semantic_reviewable,
  ])
}

function summaryVersion(summary: RunReviewSummary, current: RunArtifactCaseV2) {
  return [summary.correctness, summary.answer_support].map(axis => {
    const row = axis.cases.find(item => item.case_id === current.case_id && item.repetition === current.repetition &&
      item.artifact_case_digest === current.case_digest)
    return version(axis.batch_status, row)
  })
}

interface Snapshot {
  summary: RunReviewSummary
  refresh: number
  revision: number
}

/** Read the selected ledger even when idle. Another client can start and finish
 * a batch between polls. Scan the full Run only on a change or explicit refresh.
 */
export function useCaseReviews(runId: string, current: RunArtifactCaseV2 | null, refresh: number) {
  const [summary, setSummary] = useState<RunReviewSummary | null>(null)
  const snapshot = useRef<Snapshot | null>(null)
  const [loaded, setLoaded] = useState<CaseReviewOverlay | null>(null)
  const [summaryFailed, setSummaryFailed] = useState(false)
  const [overlayFailed, setOverlayFailed] = useState(false)
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    if (!current) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: number
    let previous: string | undefined
    const cached = snapshot.current
    const valid = cached && cached.summary.run_id === runId && cached.refresh === refresh && cached.revision === revision
    let synced = valid ? summaryVersion(cached.summary, current) : null
    let needsSummary = !synced

    const read = async () => {
      try {
        const result = await api.caseReviews(runId, current.case_id, current.repetition, signal)
        if (signal.aborted) return
        const next = reviewForCase(runId, current, result)
        if (!next) throw new Error('Review does not match the selected case')
        setOverlayFailed(false)
        const axes = [next.answer_correctness, next.answer_support]
        const versions = axes.map(axis => version(axis.batch_status, axis))
        const ledger = JSON.stringify([versions, axes.map(axis => axis.review.history.length)])
        if (previous !== ledger) {
          previous = ledger
          setLoaded(next)
          needsSummary ||= versions.some((value, index) => value !== synced?.[index])
        }
      } catch {
        if (signal.aborted) return
        previous = undefined
        setLoaded(null)
        setOverlayFailed(true)
      }

      if (needsSummary) {
        try {
          const next = await api.runReviewSummary(runId, signal)
          if (signal.aborted) return
          if (next.schema_version !== 'run-review-summary/3' || next.run_id !== runId) {
            throw new Error('Review summary does not match the selected Run')
          }
          synced = summaryVersion(next, current)
          snapshot.current = { summary: next, refresh, revision }
          setSummary(next)
          setSummaryFailed(false)
          needsSummary = false
        } catch {
          if (signal.aborted) return
          snapshot.current = null
          setSummaryFailed(true)
        }
      }
      // Wait for both responses before scheduling the next poll. Slow scans
      // cannot pile up or arrive out of order within the same selection.
      timer = window.setTimeout(read, pollIntervalMs)
    }
    void read()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [runId, current, refresh, revision])

  return {
    summary,
    overlay: current ? reviewForCase(runId, current, loaded) : null,
    summaryFailed,
    overlayFailed,
    reload: () => setRevision(value => value + 1),
  }
}
