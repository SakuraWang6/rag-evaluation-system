import type { ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import fixtures from '../../../contracts/managed-progress-v1.json'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { CaseView } from './Cases'
import { canApprove, Custody } from './Governance'
import { chartData, ReportView } from './ReportView'
import { ProgressView } from './ReviewPanel'
import type { CaseDetail, Disclosure, Domain, Report, Snapshot } from './types'

const render = (node: ReactNode) => renderToStaticMarkup(<LocaleProvider>{node}</LocaleProvider>)
const grant: Disclosure = {
  disclosure_id: 'permit', expires_at: '2099-01-01T00:00:00Z', scope: 'DISCLOSED', report_digest: 'sha256:' + 'f'.repeat(64),
}
const pin = { visibility: 'DISCLOSED' as const, report_digest: grant.report_digest, study_id: 'study', registration_id: 'reg' }
const arm = { answerable: 20, correct: 15, judged: 20, pass_rate: .75, correct_refusals: 1, unanswerable: 1 }
const domain: Domain = {
  domain: 'finance', documents: 1, wins: 6, ties: 13, losses: 1, paired: 20, missing: 0, planned: 20, delta: .25,
  arms: [
    { ...arm, arm_code: 'A', primary: true, tokens_per_query: 410 },
    { ...arm, arm_code: 'B', primary: true, pass_rate: 1, correct: 20, tokens_per_query: 680 },
    { ...arm, arm_code: 'reference', primary: false, tokens_per_query: 100 },
  ],
  document_results: [{ member_id: 'doc-X', paired: 20, planned: 20, missing: 0, delta: .25,
    arms: [{ ...arm, run_id: 'run', arm_code: 'A' }] }],
  inference: {
    status: 'DESCRIPTIVE', effect: 'UNDETERMINED', reasons: ['INSUFFICIENT_DOCUMENTS'], minimum_documents: 20,
    complete_documents: 1, minimum_gain: .02, evidence_coverage: .8, lower: null, upper: null, p_value: null, adjusted_p_value: null,
  },
}
const item = { domain: 'finance', case_id: 'F03-Q02', repetition: 1, run_id: 'run', arm_code: 'A' }
const report: Report = {
  ...pin, classification: 'EXPLORATORY', comparison_eligible: true, metering_complete: true, version: 'managed-report/2',
  domains: [domain, { ...domain, domain: 'papers' }], case_index: [item], inference: {
    data_kind: 'SYNTHETIC', method: null, correction: null, primary_test: null, interval: null, seed: null,
    resamples: null, family_size: 2, confidence_level: null, effect: 'NOT_ESTABLISHED',
  },
}
const present = (value: Report) => render(<ReportView report={value} grant={grant} onDenied={vi.fn()} />)

describe('study disclosure boundaries', () => {
  it('labels the manual snapshot without claiming that the running study itself stopped', () => {
    const value = { ...fixtures.sealedProgress.data, status: 'RUNNING', subscription_allowed: false } as Snapshot
    const html = render(<ProgressView progress={{ phase: 'readonly', value }} refresh={vi.fn()} />)
    for (const text of ['Read-only snapshot', 'Refresh progress', 'Running', '204', '300']) expect(html).toContain(text)
    expect(html).not.toMatch(/Reconnecting|Final snapshot|Stopped/)
  })

  it('shows only counters before a separate approval, including at completion', () => {
    for (const input of [fixtures.sealedProgress.data, fixtures.sealedTerminal.data]) {
      const value = { ...input, ...item, report, transition: 'VERIFIED', query_tokens: 680 } as Snapshot
      const html = render(<ProgressView progress={{ phase: 'terminal', value }} />)
      expect(html).toContain(String(input.completed))
      expect(html).toContain('300')
      expect(html).not.toMatch(/F03-Q02|finance|papers|680|VERIFIED|sha256|case_index|Open report|download|href|Pass rate/)
    }
  })

  it('shows recovery and explicit development receipts', () => {
    const value = fixtures.developmentReceipt.data as Snapshot
    expect(render(<ProgressView progress={{ phase: 'live', value }} />)).toContain('dev-01')
    expect(render(<ProgressView progress={{ phase: 'live', value: fixtures.developmentRecovery.data as Snapshot }} />))
      .toContain('Resuming from verified checkpoints')
  })

  it('shows server-provided denominators, inference limits and an eligible primary pair', () => {
    const html = present(report)
    for (const part of ['finance', 'papers', 'F03-Q02', 'Synthetic data', 'Descriptive only', 'Too few documents',
      'doc-X', '15 / 20 / 20', '+25 pp', 'role="img"']) expect(html).toContain(part)
    expect(chartData(report, domain).map(row => row.arm_code)).toEqual(['A', 'B'])
    expect(html).not.toMatch(/download|href=|Gold|source_path/)
  })

  it('renders historical and incomplete reports without manufacturing a point or zero cost', () => {
    const missing = { ...domain, delta: null, missing: 2, arms: domain.arms.map(a => ({ ...a, tokens_per_query: null })) }
    const historical = { ...report, version: undefined, comparison_eligible: undefined, metering_complete: undefined,
      inference: undefined, domains: [{ ...missing, document_results: undefined, inference: undefined }] }
    expect(present(historical)).toContain('Historical report')
    expect(present(historical)).toContain('Unknown')
    for (const value of [historical, { ...report, comparison_eligible: false }, { ...report, metering_complete: false },
      { ...report, domains: [missing] }]) expect(present(value)).not.toContain('role="img"')
  })

  it('distinguishes guarded inference, historical bootstrap and an inconsistent method', () => {
    const modern = {
      ...report.inference!, seed: 17, resamples: 2000, method: 'document-bootstrap/2',
      primary_test: 'hoeffding_guarded_bootstrap_greater', interval: 'bonferroni_basic_hoeffding', correction: 'holm',
    }
    const current = present({ ...report, inference: modern })
    for (const label of [modern.method, modern.primary_test, modern.interval, 'Hoeffding bounds', 'Bootstrap seed']) {
      expect(current).toContain(label)
    }
    const original = { ...modern, method: 'document-bootstrap/1',
      primary_test: 'centered_bootstrap_greater', interval: 'bonferroni_basic' }
    const historic = present({ ...report, inference: original, domains: [{ ...domain, inference: {
      ...domain.inference!, status: 'ESTIMATED', reasons: ['UNCALIBRATED_BOOTSTRAP'], effect: 'INCONCLUSIVE',
    } }] })
    expect(historic).toContain('Inconclusive')
    expect(historic).toContain('uncalibrated')
    const positive = present({ ...report, inference: { ...original, effect: 'BOTH_DOMAINS_IMPROVED' },
      domains: [{ ...domain, inference: { ...domain.inference!, status: 'ESTIMATED', reasons: [],
        effect: 'PRACTICAL_GAIN', lower: 0.1, upper: 0.2, adjusted_p_value: 0.0012 } }] })
    expect(positive).toContain('Historical decision · Improvement in both domains')
    expect(positive).toContain('Historical decision · Practical gain')
    expect(positive.match(/uncalibrated and cannot support a current confirmatory conclusion/g)).toHaveLength(2)
    expect(positive).toContain('0.0012')
    expect(positive).toContain('+10 pp')
    const mismatch = present({ ...report, inference: { ...modern, effect: 'BOTH_DOMAINS_IMPROVED',
      interval: original.interval } })
    expect(mismatch).toContain('Inference is unavailable')
    expect(mismatch).not.toContain('Improvement in both domains')
  })

  it('shows authorized DOCX coordinates and marks unavailable stages', () => {
    const detail: CaseDetail = {
      ...pin, ...item, answer: '17 million USD', question: 'Revenue?', verdict: 'correct',
      evidence: [{ rank: 1, snippet: 'extracted', locations: [{ table_index: 0, row_index: 1, column_index: 2 }] }],
      stages: [{ stage: 'candidate', observation_status: 'observed', completeness: 'complete', item_count: 1,
        positions: [{ rank: 1, locations: [{ paragraph_index: 0 }] }] }],
    }
    const html = render(<CaseView detail={detail} />)
    for (const text of ['Table 0 · Row 1 · Column 2', 'Paragraph 0', 'Ranking', 'Unavailable', '17 million USD']) {
      expect(html).toContain(text)
    }
    expect(html).not.toMatch(/href=|download|Gold/)
  })

  it('keeps approval independent of registration and recipient even when an actor changes roles', () => {
    const review = { registration_id: 'reg', registered_by: 'one', decision: 'PENDING', reports_available: false }
    const approver = { subject_id: 'two', role: 'approver' } as const
    expect(canApprove(approver, review, 'one')).toBe(true)
    expect(canApprove({ ...approver, subject_id: 'one' }, review)).toBe(false)
    expect(canApprove(approver, review, ' two ')).toBe(false)
    expect(canApprove({ ...approver, role: 'custodian' }, review)).toBe(false)
    expect(render(<Custody />)).not.toMatch(/Approve|Case evidence|Open report/)
  })
})
