import { describe, expect, it } from 'vitest'
import { authoringJobProgressLabel, authoringPollTargets, authoringRecoveryKinds, isAuthoringJobActive, visibleAuthoringJob } from './authoringBackground'
import type { AuthoringAnalysisJob, AuthoringGenerationJob } from './types'

const analysisJob = (id: string, state: AuthoringAnalysisJob['state']): AuthoringAnalysisJob => ({
  job_id: id,
  authoring_dataset_id: 'dataset-a',
  state,
  phase: state,
  phase_detail: '',
  requested_at: '2026-09-12T00:00:00Z',
  started_at: null,
  completed_at: state === 'completed' ? '2026-09-12T00:00:01Z' : null,
  cancel_requested: false,
  error_code: null,
  error_detail: null,
  processed_records: state === 'completed' ? 14_181 : 240,
  total_records: 14_181,
  progress_percent: state === 'completed' ? 100 : 2,
})

const generationJob = (id: string, state: AuthoringGenerationJob['state']): AuthoringGenerationJob => ({
  job_id: id,
  authoring_dataset_id: 'dataset-b',
  provider: 'ollama',
  seed: 0,
  remote_consent: false,
  state,
  items: [
    { target_id: 'one', state: 'succeeded', attempts: 1, candidate_id: 'candidate-one', error_code: null, error_detail: null, started_at: null, completed_at: null },
    { target_id: 'two', state: 'running', attempts: 1, candidate_id: null, error_code: null, error_detail: null, started_at: null, completed_at: null },
  ],
  requested_at: '2026-09-12T00:00:00Z',
  started_at: null,
  completed_at: null,
  cancel_requested: false,
})

describe('authoring background visibility', () => {
  it('uses a bounded state-aware recovery scan, including interrupted parse retries', () => {
    expect(authoringRecoveryKinds('uploaded')).toEqual(['analysis'])
    expect(authoringRecoveryKinds('analyzed')).toEqual(['discovery'])
    expect(authoringRecoveryKinds('review_required')).toEqual(['discovery', 'generation', 'quality'])
    expect(authoringRecoveryKinds('interrupted')).toEqual(['analysis', 'discovery', 'generation', 'quality'])
    expect(authoringRecoveryKinds('formal_released')).toEqual([])
  })

  it('recurringly polls only known live jobs, never four endpoints for every workspace', () => {
    const liveAnalysis = analysisJob('analysis-live', 'running')
    const settledAnalysis = analysisJob('analysis-done', 'completed')
    const liveGeneration = generationJob('generation-live', 'queued')
    expect(authoringPollTargets({
      'dataset-a': { analysis: liveAnalysis, discovery: null, generation: null, quality: null },
      'dataset-b': { analysis: settledAnalysis, generation: liveGeneration },
      'dataset-c': {},
    })).toEqual([
      { datasetId: 'dataset-a', kind: 'analysis' },
      { datasetId: 'dataset-b', kind: 'generation' },
    ])
    expect(authoringPollTargets({ 'dataset-a': { analysis: liveAnalysis } }, 'dataset-a')).toEqual([])
  })

  it('keeps the live job visible and presents useful progress', () => {
    const live = analysisJob('analysis-live', 'running')
    expect(visibleAuthoringJob([analysisJob('analysis-old', 'completed'), live])).toBe(live)
    expect(isAuthoringJobActive(live)).toBe(true)
    expect(authoringJobProgressLabel(live)).toEqual({ completed: 240, total: 14_181, percent: 2 })
    expect(authoringJobProgressLabel(generationJob('generation-live', 'running'))).toEqual({ completed: 1, total: 2, percent: 50 })
  })
})
