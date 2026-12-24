import { useCallback, useEffect, useState } from 'react'

import { api } from '../api'
import type {
  AuthoringCandidate,
  AuthoringDataset,
  AuthoringQualityJob,
  AuthoringTarget,
  CandidateQualityAssessment,
  QualityDimension,
} from '../types'
import { isAuthoringJobActive } from './background'
import { currentQualityAssessment, type AlternativeReviewDraft } from './review'

interface ReviewDraft {
  scope: string
  verified: Partial<Record<QualityDimension, boolean>>
  alternatives: AlternativeReviewDraft
  reason: string
  selfReview?: boolean
}

interface CandidateReview {
  assessments?: CandidateQualityAssessment[]
  draft?: ReviewDraft
  request?: symbol
  conflict?: boolean
  error?: string
  refreshedCount?: number
}

export interface CandidateReviewForm extends Pick<CandidateReview, 'conflict' | 'error' | 'refreshedCount'> {
  quality: CandidateQualityAssessment | null
  draft: ReviewDraft
  loading: boolean
  onLoad: () => void
  onRefresh: () => void
  onChange: (patch: Partial<Pick<ReviewDraft, 'reason' | 'verified' | 'alternatives'>>) => void
}

function hasUnsavedDecision({ draft }: CandidateReview) {
  return draft && (draft.reason.trim() || Object.values(draft.verified).some(Boolean) ||
    Object.values(draft.alternatives).some(item => item.decision || item.reason.trim()))
}

// Keep drafts across trips to the document reader. A draft is usable only for
// the exact question, Gold, assessment and reviewer that produced it.
export function useCandidateReviews(dataset: AuthoringDataset | null, job: AuthoringQualityJob | null) {
  const datasetId = dataset?.authoring_dataset_id
  const [reviewer, setIdentity] = useState('local-reviewer')
  const [reviews, setReviews] = useState<Record<string, CandidateReview>>({})

  useEffect(() => { setReviews({}) }, [datasetId])

  function setReviewer(identity: string) {
    setIdentity(identity)
    setReviews(current => Object.fromEntries(Object.entries(current).map(([id, { assessments }]) => [id, { assessments }])))
  }

  const load = useCallback(async (id: string, action: 'load' | 'refresh') => {
    if (!datasetId) return
    const request = Symbol()
    setReviews(current => ({ ...current, [id]: { request } }))
    const finish = (review: CandidateReview) => setReviews(current =>
      current[id]?.request === request ? { ...current, [id]: review } : current)
    try {
      if (action === 'load') {
        finish({ assessments: await api.authoringCandidateQualityAssessments(datasetId, id) })
      } else {
        const assessment = await api.refreshAuthoringCandidateStructuralQualityAssessment(datasetId, id)
        finish({ assessments: [assessment], refreshedCount: assessment.alternative_candidates.length })
      }
    } catch (cause) {
      finish({ error: cause instanceof Error ? cause.message : String(cause) })
    }
  }, [datasetId])

  useEffect(() => {
    if (!job || !datasetId || job.authoring_dataset_id !== datasetId || isAuthoringJobActive(job)) return
    const items = job.items.filter(item => item.state === 'succeeded' && item.assessment_id)
    if (!items.length) return
    const request = Symbol()
    setReviews(current => {
      const next = { ...current }
      for (const item of items) next[item.candidate_id] = { request }
      return next
    })
    const finish = (results: CandidateQualityAssessment[], error?: string) => {
      const byId = new Map(results.map(result => [result.assessment_id, result]))
      setReviews(current => {
        const next = { ...current }
        for (const { candidate_id: id, assessment_id } of items) {
          if (current[id]?.request !== request) continue
          const receipt = assessment_id && byId.get(assessment_id)
          next[id] = receipt && receipt.candidate_id === id ? { assessments: [receipt] } : { error }
        }
        return next
      })
    }
    let cancelled = false
    void api.authoringQualityJobAssessments(datasetId, job.job_id).then(
      results => { if (!cancelled) finish(results) },
      cause => { if (!cancelled) finish([], cause instanceof Error ? cause.message : String(cause)) },
    )
    return () => {
      cancelled = true
      // A newer batch may have no successful items. Release only this
      // request's pending candidates so manual loading stays available.
      finish([])
    }
  }, [datasetId, job?.job_id, job?.state])

  function invalidate(id: string) {
    setReviews(current => {
      if (!current[id]) return current
      const next = { ...current }
      delete next[id]
      return next
    })
  }

  function markConflict(id: string) {
    setReviews(current => ({ ...current, [id]: { conflict: true } }))
  }

  function markSelfReview(id: string) {
    const submitted = reviews[id]?.draft
    setReviews(current => submitted && current[id]?.draft === submitted
      ? { ...current, [id]: { ...current[id], draft: { ...submitted, selfReview: true } } }
      : current)
  }

  function forCandidate(candidate: AuthoringCandidate, target: AuthoringTarget | undefined): CandidateReviewForm {
    const id = candidate.candidate_id
    const review = reviews[id] ?? {}
    const quality = currentQualityAssessment(review.assessments ?? [], candidate, dataset, target)
    const scope = JSON.stringify([datasetId, id, candidate.version, candidate.question, candidate.answer_evidence,
      reviewer, quality?.assessment_id, quality?.binding])
    const draft: ReviewDraft = review.draft?.scope === scope
      ? review.draft
      : { scope, verified: {}, alternatives: {}, reason: '' }
    return {
      quality, draft,
      loading: Boolean(review.request),
      conflict: review.conflict,
      error: review.error,
      refreshedCount: review.refreshedCount,
      onLoad: () => void load(id, 'load'),
      onRefresh: () => void load(id, 'refresh'),
      onChange: patch => {
        setReviews(current => ({ ...current, [id]: { ...current[id], draft: { ...draft, ...patch } } }))
      },
    }
  }

  return {
    reviewer, setReviewer, forCandidate, invalidate, markSelfReview, markConflict,
    dirty: Object.values(reviews).some(hasUnsavedDecision),
  }
}
