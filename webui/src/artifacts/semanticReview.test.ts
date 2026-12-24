import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api'
import type { CaseReviewOverlay } from '../types'
import { canRequestSemanticReview, reviewForCase } from './presentation'

afterEach(() => vi.unstubAllGlobals())

describe('semantic case reviews', () => {
  it('requires both a reviewable answer and explicit model eligibility for the selected axis', () => {
    expect(canRequestSemanticReview(undefined)).toBe(false)
    expect(canRequestSemanticReview({ reviewable: false, semantic_reviewable: true })).toBe(false)
    expect(canRequestSemanticReview({ reviewable: true, semantic_reviewable: false })).toBe(false)
    expect(canRequestSemanticReview({ reviewable: true, semantic_reviewable: true })).toBe(true)
  })

  it('retains the history of an unavailable answer without enabling edits', () => {
    const identity = { case_id: 'case-1', repetition: 1, case_digest: 'before' }
    const overlay = {
      schema_version: 'case-review-overlay/3', run_id: 'run-1', case_id: 'case-1',
      repetition: 1, artifact_case_digest: 'before',
      answer_correctness: {
        reviewable: false, semantic_reviewable: false, unavailable_reason: 'answer_unavailable', effective_verdict: 'unavailable', effective_source: 'rule',
        review_revision: null, review: { history: [{ verdict: 'correct' }] },
      },
    } as CaseReviewOverlay
    const result = reviewForCase('run-1', identity, overlay)
    expect(result?.answer_correctness.reviewable).toBe(false)
    expect(result?.answer_correctness.effective_verdict).toBe('unavailable')
    expect(result?.answer_correctness.review.history).toHaveLength(1)
    expect(reviewForCase('run-2', identity, overlay)).toBeNull()
    expect(reviewForCase('run-1', { ...identity, repetition: 2 }, overlay)).toBeNull()
    expect(reviewForCase('run-1', { ...identity, case_digest: 'after' }, overlay)).toBeNull()
    expect(reviewForCase('run-1', { ...identity, case_id: 'case-2' }, overlay)).toBeNull()
  })

  it('carries fresh remote consent for semantic case reviews and exposes cancellation', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.semanticReviewCase('run-a', 'case-a', 2, true)
    await api.semanticReviewAnswerSupport('run-a', 'case-a', 2, true)
    await api.cancelSemanticReview('run-a', 'answer-support')
    await api.startSemanticReviewBatch('run-a', 'answer-correctness')
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({ remote_consent: true })
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({ remote_consent: true })
    expect(new URL(String(fetchMock.mock.calls[2][0])).pathname).toBe('/api/v1/runs/run-a/semantic-reviews/answer-support/cancel')
    expect(new URL(String(fetchMock.mock.calls[3][0])).pathname).toBe('/api/v1/runs/run-a/semantic-reviews/answer-correctness')
  })
})
