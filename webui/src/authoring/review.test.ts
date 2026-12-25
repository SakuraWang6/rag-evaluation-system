import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api'
import {
  buildHumanVerifiedDecision,
  authoringAdmissionReasonMessageKey,
  authoringTargetRationaleMessageKey,
  canonicalAnswerEditorText,
  generationEligibleTargets,
  matchingAuthoringTargets,
  requiredQualityDimensions,
  resolutionForAnswerKind,
  resolutionWithEditedCanonical,
  selectedTargetInWindow,
  visibleTargetWindow,
} from './review'
import type { AuthoringTarget } from '../types'

afterEach(() => vi.unstubAllGlobals())

const target = (id: string, admission: AuthoringTarget['admission_state']): AuthoringTarget => ({
  target_id: id,
  capability: 'single_document_retrieval',
  source_object_ids: ['object-1'],
  primary_object_ids: ['object-1'],
  context_object_ids: [],
  retrieval_route: ['vector'],
  distractor_object_ids: [],
  confidence: 1,
  discovery_method: 'rule',
  flags: [],
  rationale: 'source fact',
  target_revision_digest: 'a'.repeat(64),
  assessment_result: admission === 'ADMITTED' ? 'PASS' : null,
  admission_state: admission,
  generation_eligible: admission === 'ADMITTED',
  admission_assessments: [],
})

describe('authoring safety contracts', () => {
  it('maps deterministic authoring rationale and admission codes to localized copy', () => {
    expect(authoringTargetRationaleMessageKey('repeated entity/value across sections')).toBe('product.authoring.rationale.crossSection')
    expect(authoringTargetRationaleMessageKey('candidate discovered from rule, ollama')).toBe('product.authoring.rationale.rediscovered')
    expect(authoringTargetRationaleMessageKey('reviewer wrote this sentence')).toBeNull()
    expect(authoringAdmissionReasonMessageKey('semantic_relation_requires_human')).toBe('product.authoring.admissionCode.semanticHumanReview')
    expect(authoringAdmissionReasonMessageKey('future_server_code')).toBeNull()
  })

  it('fails closed and submits only explicitly admitted targets', () => {
    expect(generationEligibleTargets([
      target('pending', 'PENDING'),
      target('admitted', 'ADMITTED'),
      target('rejected', 'REJECTED'),
    ]).map((item) => item.target_id)).toEqual(['admitted'])
  })

  it('falls back to the first visible target instead of retaining a filtered-out selection', () => {
    const visible = [target('visible-a', 'ADMITTED'), target('visible-b', 'ADMITTED')]
    expect(selectedTargetInWindow(visible, 'hidden-old')?.target_id).toBe('visible-a')
    expect(selectedTargetInWindow(visible, 'visible-b')?.target_id).toBe('visible-b')
    expect(selectedTargetInWindow([], 'hidden-old')).toBeNull()
  })

  it('keeps every large-workspace target reachable through stable pages', () => {
    const targets = Array.from({ length: 4278 }, (_, index) => target(`target-${String(index).padStart(4, '0')}`, 'ADMITTED'))
    expect(visibleTargetWindow(targets, '', 80, 0)).toHaveLength(80)
    expect(visibleTargetWindow(targets, '', 80, 4240).map((item) => item.target_id)).toEqual(targets.slice(4240).map((item) => item.target_id))
    expect(matchingAuthoringTargets(targets, 'target-4277').map((item) => item.target_id)).toEqual(['target-4277'])
  })

  it('preserves the canonical answer shape when the reviewer changes its kind', () => {
    const text = { answer_kind: 'text' as const, canonical_answer: '甲 · 乙', accepted_values: [] }
    const setAnswer = resolutionForAnswerKind(text, 'set')
    expect(setAnswer.canonical_answer).toEqual(['甲', '乙'])
    expect(canonicalAnswerEditorText(setAnswer)).toBe('甲\n乙')
    expect(resolutionWithEditedCanonical(setAnswer, '甲\n乙\n甲').canonical_answer).toEqual(['甲', '乙'])
    expect(resolutionForAnswerKind(setAnswer, 'numeric').canonical_answer).toBe('甲；乙')
    expect(resolutionForAnswerKind(text, 'abstain').canonical_answer).toBeNull()
  })

  it('builds the exact HUMAN_VERIFIED decision and rejects an omitted equivalent', () => {
    const alternative = {
      alternative_id: 'alternative-1',
      canonical_object_id: 'object-2',
      discovery_methods: ['answer_match'],
      score: 1,
      rationale: 'same value elsewhere',
      exact_normalized_witness: true,
    }
    expect(() => buildHumanVerifiedDecision('Checked exact question, answer and Gold.', [alternative], {
      'alternative-1': { decision: 'not_equivalent', reason: 'Different scope.' },
    }, [])).toThrow(/incomplete/)
    const decision = buildHumanVerifiedDecision('Checked exact question, answer and Gold.', [alternative], {
      'alternative-1': { decision: 'not_equivalent', reason: 'Different scope.' },
    }, requiredQualityDimensions)
    expect(decision.findings).toHaveLength(11)
    expect(decision.findings.every((item) => item.audit_method === 'HUMAN_VERIFIED' && item.judgment === 'PASS')).toBe(true)
    expect(decision.evidence_complete).toBe(true)
    expect(() => buildHumanVerifiedDecision('Checked.', [alternative], {
      'alternative-1': { decision: 'equivalent', reason: 'Also proves the answer.' },
    }, requiredQualityDimensions)).toThrow(/added to Gold/)
  })

  it('sends a typed admission review and exact quality decision body', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.reviewAuthoringTargetAdmission('dataset-a', 'target-a', 'PASS', 'reviewer-a', 'Verified the primary evidence atom.')
    const quality = buildHumanVerifiedDecision('Verified exact payload.', [], {}, requiredQualityDimensions)
    await api.reviewAuthoringCandidate('dataset-a', 'candidate-a', 3, 'accept', 'reviewer-b', '', undefined, undefined, quality)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({ decision: 'PASS', reviewer: 'reviewer-a', reason: 'Verified the primary evidence atom.' })
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toMatchObject({ expected_candidate_version: 3, quality_decision: quality })
  })

  it('sends explicit batch admission and correction-revision requests', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ targets: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.batchAdmitAuthoringTargets('dataset-a', ['target-a', 'target-b'], 'reviewer-a', 'verified together')
    await api.createAuthoringTargetRevision('dataset-a', 'target-a', 'reviewer-a', 'correct terminal decision')
    expect(new URL(String(fetchMock.mock.calls[0][0])).pathname).toBe('/api/v1/authoring/datasets/dataset-a/targets/admission-reviews/batch')
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({ target_ids: ['target-a', 'target-b'], reviewer: 'reviewer-a', reason: 'verified together' })
    expect(new URL(String(fetchMock.mock.calls[1][0])).pathname).toBe('/api/v1/authoring/datasets/dataset-a/targets/target-a/revisions')
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({ reviewer: 'reviewer-a', reason: 'correct terminal decision' })
  })

  it('reruns the local structural quality check through the explicit candidate endpoint', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.refreshAuthoringCandidateStructuralQualityAssessment('dataset-a', 'candidate-a')
    const [url, init] = fetchMock.mock.calls[0]
    expect(new URL(String(url)).pathname).toBe('/api/v1/authoring/datasets/dataset-a/candidates/candidate-a/quality-assessments/structural')
    expect(init?.method).toBe('POST')
  })

  it('carries fresh consent in every remote authoring request and retry', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)
    await api.createAuthoringDiscoveryJob('dataset-a', 'remote', true)
    await api.retryAuthoringDiscoveryJob('dataset-a', 'job-a', true)
    await api.createAuthoringGenerationJob('dataset-a', ['target-a'], 'remote', true)
    await api.retryAuthoringGenerationJob('dataset-a', 'job-b', undefined, true)
    await api.generateAuthoringAnswer('dataset-a', 'candidate-a', 2, 'remote', true)
    await api.createAuthoringQualityJob('dataset-a', ['candidate-a'], 'remote', true)
    await api.retryAuthoringQualityJob('dataset-a', 'job-c', undefined, true)
    for (const [, init] of fetchMock.mock.calls) expect(JSON.parse(String(init?.body)).remote_consent).toBe(true)
  })
})
