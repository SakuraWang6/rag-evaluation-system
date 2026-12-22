import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api'

afterEach(() => vi.unstubAllGlobals())

describe('semantic case reviews', () => {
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
