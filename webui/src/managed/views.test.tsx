import type { ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import fixtures from '../../../contracts/managed-progress-v1.json'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { CaseView } from './Cases'
import { canApprove, Custody } from './Governance'
import { reportPage } from './ReportRows'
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
const plain = (html: string) => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ')

describe('frozen evidence and document denominators', () => {
  const base = { ...arm, evidence_observed: 20, evidence_observation_rate: 1, evidence_complete_rate: 0,
    evidence_complete: 0, evidence_partial: 0, evidence_missing: 0, evidence_unavailable: 0 }
  const current: Domain = {
    ...domain, documents: 2, primary_documents: 1, refusal_only_documents: 1,
    inference: { ...domain.inference!, minimum_evidence_observation_rate: .85, evidence_coverage: undefined,
      reasons: ['INSUFFICIENT_OBSERVATION'] },
    arms: [
      { ...base, arm_code: 'A', primary: true, evidence_missing: 20 },
      { ...base, arm_code: 'B', primary: true, evidence_partial: 20 },
      { ...base, arm_code: 'C', evidence_complete: 20, evidence_complete_rate: 1 },
      { ...base, arm_code: 'D', evidence_observed: 0, evidence_observation_rate: 0, evidence_complete_rate: null,
        evidence_unavailable: 20, evidence_unavailable_reasons: { execution_failed: 4, no_trace: 7, unlocalized: 9 } },
    ],
    document_results: [...domain.document_results!, {
      member_id: 'doc-refusal', questions: 0, planned: 0, paired: 0, missing: 0, delta: null,
      arms: [{ ...arm, run_id: 'refusal-run', arm_code: 'A', answerable: 0, correct: 0, judged: 0, pass_rate: null }],
    }],
  }
  it('separates support eligibility, decisive judgments and Gold evidence on the frozen report', () => {
    const rows = current.arms.slice(0, 2).map((arm, i) => ({
      ...arm, queries: 21,
      answer_support: i === 0
        ? { counts: { supported: 3, unsupported: 1, needs_review: 1, not_reviewed: 16 },
            coverage: { eligible: 8, judged: 4, supported_rate: .75, unavailable_reasons: { context_empty: 13 } } }
        : { counts: { supported: 0, unsupported: 0, needs_review: 0, not_reviewed: 21 },
            coverage: { eligible: 0, judged: 0, supported_rate: null, unavailable_reasons: { context_content_missing: 21 } } },
    }))
    const text = plain(present({ ...report, version: 'managed-report/4', domains: [{ ...current, arms: rows }] }))
    expect(text).toContain('Complete / observed trials')
    expect(text).toContain('Supported / judged trials')
    expect(text).toContain('A 8 / 21 75% 3 / 4 1 3 13 Empty context · 13')
    expect(text).toContain('B 0 / 21 N/A 0 / 0 0 0 21 Missing context text · 21')
    expect(plain(modern(current))).not.toContain('Supported / judged trials')
  })
  it('shows a frozen decision only where context was available for the case', () => {
    const detail: CaseDetail = { ...pin, ...item, question: 'Duration?', answer: '42 ms', verdict: 'correct',
      evidence: [], evidence_result: 'no_trace',
      answer_support: { verdict: null, source: null, revision: 0, unavailable_reason: 'context_unobserved' } }
    const absent = plain(render(<CaseView detail={detail} />))
    expect(absent).toContain('Correct')
    expect(absent).toContain('Final-context support · No context trace')
    expect(absent).not.toContain('Supported ·')
    const reviewed = plain(render(<CaseView detail={{ ...detail, evidence_result: 'unlocalized',
      answer_support: { verdict: 'supported', source: 'human', revision: 2, unavailable_reason: null },
    }} />))
    expect(reviewed).toContain('Final-context support · Supported · Human · Revision 2')
    expect(reviewed).toContain('Uncertain location')
  })
  const modern = (value: Domain) => present({ ...report, version: 'managed-report/3', domains: [value] })

  it('separates complete, partial, missing and unobservable counts even at 100% observation', () => {
    const text = plain(modern(current))
    expect(text).toContain('Documents 2 Eligible for primary metric 1 Refusal only 1')
    expect(text).toContain('doc-refusal Refusal only 0 0 / 0 0 N/A')
    expect(text).toContain('Evidence observation rate below minimum')
    expect(text).toContain('Minimum evidence observation rate 85%')
    expect(text).toContain('Observed / answerable trials Complete hit rate Complete / observed trials')
    expect(text).toContain('Partial hits All missing Unobservable')
    expect(text).toContain('A Primary 100% 20 / 20 0% 0 / 20 0 20 0')
    expect(text).toContain('B Primary 100% 20 / 20 0% 0 / 20 20 0 0')
    expect(text).toContain('C 100% 20 / 20 100% 20 / 20 0 0 0')
    expect(text).toContain('D 0% 0 / 20 N/A 0 / 0 0 0 20 Execution failed · 4 No context trace · 7 Uncertain location · 9')
    expect(text).not.toMatch(/Evidence coverage|NaN|Infinity|INSUFFICIENT_OBSERVATION/)
  })

  it('shows both rates in Chinese, including the reasons evidence could not be observed', () => {
    vi.stubGlobal('navigator', { languages: ['zh-CN'] })
    try {
      const text = plain(modern(current))
      for (const label of ['主指标适用 1 仅拒答 1', '证据可观测率下限 85%', '完整命中率', '部分命中 证据全缺 不可观测',
        '执行失败 · 4', '无上下文轨迹 · 7', '定位不确定 · 9']) expect(text).toContain(label)
      expect(text).not.toContain('证据覆盖率')
    } finally { vi.unstubAllGlobals() }
  })

  it('keeps a 3.001506 pp bound distinguishable from a 3 pp minimum on a large report', () => {
    const text = plain(modern({ ...current, inference: {
      ...current.inference!, minimum_gain: .03, lower: .03001506, upper: .113, p_value: .024, adjusted_p_value: .048,
    } }))
    expect(text).toContain('Minimum gain +3 pp')
    expect(text).toContain('[+3.001506 pp, +11.3 pp] p 0.024 Holm · p 0.048')
  })

  it('uses separate denominators when only a subset of answerable trials is observed', () => {
    const text = plain(modern({ ...current, arms: [{ ...base, arm_code: 'A', evidence_observed: 15,
      evidence_observation_rate: .75, evidence_complete: 9, evidence_complete_rate: .6,
      evidence_partial: 2, evidence_missing: 4, evidence_unavailable: 5, evidence_unavailable_reasons: { no_trace: 5 },
    }] }))
    expect(text).toContain('A 75% 15 / 20 60% 9 / 15 2 4 5 No context trace · 5')
    expect(text).not.toMatch(/Execution failed|Uncertain location/)
  })

  it('distinguishes no applicable documents from an actual missed pair', () => {
    const refusal = current.document_results![1]
    const onlyRefusals = plain(modern({
      ...current, documents: 1, primary_documents: 0, document_results: [refusal],
      arms: [{ ...refusal.arms[0], evidence_observation_rate: null, evidence_complete_rate: null, evidence_observed: 0,
        evidence_complete: 0, evidence_partial: 0, evidence_missing: 0, evidence_unavailable: 0 }],
      planned: 0, paired: 0, delta: null,
      inference: { ...current.inference!, complete_documents: 0, reasons: ['NO_APPLICABLE_DOCUMENTS'] },
    }))
    expect(onlyRefusals).toContain('No documents with answerable questions')
    expect(onlyRefusals).toContain('A N/A 0 / 0 N/A 0 / 0 0 0 0')
    expect(onlyRefusals).toContain('0 / 0 Missing pairs 0')
    const missing = plain(modern({ ...current, paired: 19, missing: 1, delta: null,
      inference: { ...current.inference!, complete_documents: 0, reasons: ['INCOMPLETE_PAIRS'] } }))
    expect(missing).toContain('19 / 20 Missing pairs 1')
    expect(missing).toContain('Descriptive only · Undetermined Missing pairs')
    expect(missing).not.toContain('No documents with answerable questions')
  })

  it('reads only the frozen v2 observation rate and threshold, never deriving hit counts or primary scope', () => {
    const old = { ...domain, arms: [{ ...arm, arm_code: 'A', evidence_observed: 20, evidence_coverage: 1 }],
      inference: { ...domain.inference!, reasons: ['INSUFFICIENT_COVERAGE'] } }
    const text = plain(present({ ...report, domains: [old] }))
    expect(text).toContain('Evidence observation rate below minimum')
    expect(text).toContain('Minimum evidence observation rate 80%')
    expect(text).toContain('This frozen report records how often evidence could be assessed')
    expect(text).toContain('A 100% 20 / 20')
    expect(text).not.toMatch(/Complete hit rate|Partial hits|Eligible for primary metric|Evidence coverage/)
    const first = plain(present({ ...report, version: undefined, domains: [old], inference: undefined }))
    expect(first).not.toMatch(/Context evidence|Evidence observation rate|Complete hit rate|Eligible for primary metric/)
    const incomplete = plain(modern(old))
    expect(incomplete).toContain('Minimum evidence observation rate Unknown')
    expect(incomplete).toContain('A Unknown 20 / 20 Unknown Unknown / 20')
  })
})

it('keeps every document and case addressable while rendering one page of a 5,110-document-per-domain report', () => {
  const n = 5110
  const score = (arm_code: string, answerable: number, correct: number) => ({
    arm_code, answerable, correct, judged: answerable, pass_rate: correct / answerable, unanswerable: 0, correct_refusals: 0,
  })
  const domains = ['finance', 'papers'].map(name => ({ ...domain, domain: name, documents: n,
    primary_documents: n, refusal_only_documents: 0, paired: n, planned: n, wins: n / 14, ties: n - n / 14,
    losses: 0, delta: 1 / 14, arms: [score('A', n, 0), score('B', n, n / 14)],
    document_results: Array.from({ length: n }, (_, i) => {
      const delta = Number(i % 14 === 0)
      return { member_id: name + '-doc-' + i, questions: 1, planned: 1, paired: 1, missing: 0, delta,
        arms: [score('A', 1, 0), score('B', 1, delta)].map(row => ({ ...row, run_id: name + '-' + row.arm_code + '-' + i })),
      }
    }),
  }))
  const case_index = domains.flatMap(({ domain, document_results }) => document_results.flatMap((doc, i) =>
    doc.arms.map(({ run_id, arm_code }) => ({ ...item, domain, run_id, arm_code, case_id: domain + '-case-' + i }))))
  const large = { ...report, version: 'managed-report/3' as const, domains, case_index }
  expect(case_index).toHaveLength(20440)
  expect(JSON.stringify(large).length).toBeGreaterThan(4 * 1024 * 1024)
  function checkPages<T>(rows: T[]) {
    const { pages } = reportPage(rows, 1)
    const seen = Array.from({ length: pages }, (_, n) => reportPage(rows, n + 1).items).flat()
    expect(seen).toEqual(rows)
    expect(reportPage(rows, pages).items.at(-1)).toBe(rows.at(-1))
  }
  for (const domain of domains) checkPages(domain.document_results)
  checkPages(case_index)
  const html = present(large)
  expect(html).toContain('1–16 / 5,110')
  expect(html).toContain('1–16 / 10,220')
  expect(html.match(/aria-label="Last page"/g)).toHaveLength(2)
  expect(html.match(/aria-label="Go to page"/g)).toHaveLength(2)
  expect(html).toContain('finance-doc-15')
  expect(html).not.toMatch(/finance-doc-16|finance-doc-5109|finance-case-5109|papers-case-0/)
})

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
