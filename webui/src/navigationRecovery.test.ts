import { describe, expect, it } from 'vitest'

import { resolveProductAvailabilityRoute } from './App'
import { resolveCasesRunId } from './components/ArtifactPages'

describe('deep-link recovery', () => {
  it.each(['overview', 'new-evaluation', 'datasets', 'llm'] as const)(
    'redirects unavailable product route %s to systems',
    (page) => {
      expect(resolveProductAvailabilityRoute(page, false)).toBe('systems')
      expect(resolveProductAvailabilityRoute(page, true)).toBe(page)
    },
  )

  it('does not alter routes that remain available without the product layer', () => {
    expect(resolveProductAvailabilityRoute('runs', false)).toBe('runs')
    expect(resolveProductAvailabilityRoute('cases', false)).toBe('cases')
  })

  it('falls back from an unknown run to the first valid run', () => {
    const runs = [{ run_id: 'run-first' }, { run_id: 'run-second' }]
    expect(resolveCasesRunId(runs, 'missing-run')).toBe('run-first')
    expect(resolveCasesRunId(runs, 'run-second')).toBe('run-second')
  })

  it('returns an explicit empty selection when no runs exist', () => {
    expect(resolveCasesRunId([], 'missing-run')).toBe('')
  })
})
