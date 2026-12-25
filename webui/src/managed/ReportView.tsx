import { useState } from 'react'
import { BarChart3, Files, Fingerprint, Waypoints } from 'lucide-react'
import { Cases } from './Cases'
import { methodVersion } from './comparison'
import { ReportRows } from './ReportRows'
import { Reference, shortId, useCopy } from './shared'
import type { Arm, Disclosure, Domain, Report } from './types'

type Measured = Arm & { pass_rate: number; tokens_per_query: number }

export function chartData(report: Report, domain: Domain) {
  if (report.comparison_eligible !== true || report.metering_complete !== true) return []
  const primary = domain.arms.filter(row => row.primary === true)
  const measured = primary.filter((row): row is Measured => Number.isFinite(row.tokens_per_query)
    && row.tokens_per_query! >= 0 && Number.isFinite(row.pass_rate) && row.pass_rate! >= 0 && row.pass_rate! <= 1)
  return measured.length === 2 && primary.length === 2 ? measured : []
}

function Plot({ report, domain }: { report: Report; domain: Domain }) {
  const { m, percent, formatNumber } = useCopy()
  const data = chartData(report, domain)
  const ceiling = Math.max(1, ...data.map(item => Math.ceil(item.tokens_per_query)))
  return <figure className="plot">
    <figcaption><BarChart3 size={17} />{m('cost')}</figcaption>
    {data.length ? <>
      <svg viewBox="0 0 340 185" role="img" aria-label={m('cost')}>
        {[0, 0.5, 1].map(p => <g key={p} transform={`translate(0 ${152 - p * 118})`}>
          <line x1="43" y1="0" x2="310" y2="0" />
          <text x="35" y="4" textAnchor="end">{percent(p)}</text>
        </g>)}
        <text x="43" y="17">{m('pass')}</text>
        <text x="43" y="170">0</text>
        <text x="175" y="170" textAnchor="middle">{m('tokens')}</text>
        <text x="310" y="170" textAnchor="end">{formatNumber(ceiling)}</text>
        {data.map((item, i) => <g key={item.arm_code} transform={`translate(${43 + 267 * item.tokens_per_query / ceiling} ${152 - item.pass_rate * 118})`}>
          <title>{item.arm_code} · {percent(item.pass_rate)} · {formatNumber(item.tokens_per_query)}</title>
          <circle r={i ? 4.5 : 8} fill={i ? '#ca631f' : '#136854'} />
        </g>)}
      </svg>
      <div>{data.map(row => <span key={row.arm_code}>{row.arm_code} · {percent(row.pass_rate)}</span>)}</div>
    </> : <p>{m('noCost')}</p>}
  </figure>
}

function inconsistent(plan: Report['inference']) {
  if (!plan) return false
  if (!plan.method) return plan.primary_test != null || plan.interval != null || plan.correction != null
  return plan.correction !== 'holm' || !plan.interval || !methodVersion(plan.method, plan.primary_test, plan.interval)
}

function Effect({ method, effect, status }: { method: string | null; effect: string; status?: string }) {
  const { m, code } = useCopy()
  const original = method === 'document-bootstrap/1'
    && ['BOTH_DOMAINS_IMPROVED', 'PRACTICAL_GAIN', 'DECLINE'].includes(effect)
  if (original) return <p className="warning">
    <strong>{m('historicalDecision')} · {code(effect)}</strong><br />{m('historicalLimit')}
  </p>
  return <p className={status ? 'verdict' : undefined}>{status && code(status) + ' · '}{code(effect)}</p>
}

const evidenceReasons = ['execution_failed', 'no_trace', 'unlocalized'] as const

const hasEvidenceCounts = (version: Report['version']) => version === 'managed-report/3' || version === 'managed-report/4'

function Support({ arms }: { arms: Arm[] }) {
  const { m, code, percent, t } = useCopy()
  return <>
    <h3>{m('supportTitle')}</h3>
    <p className="muted">{m('supportRule')}</p>
    <div className="table-scroll evidence-wrap" role="region" tabIndex={0} aria-label={m('supportTitle')}>
      <table className="evidence-table">
        <thead><tr>
          <th>{m('arm')}</th><th>{m('supportEligible')}</th>
          <th>{m('supportRate')}<small>{m('supportRatio')}</small></th>
          <th>{m('supportUncertain')}</th><th>{m('supportPending')}</th><th>{m('supportUnavailable')}</th>
        </tr></thead>
        <tbody>{arms.map(arm => {
          const support = arm.answer_support
          if (!support || arm.queries == null) return <tr key={arm.arm_code}>
            <th scope="row">{arm.arm_code}</th><td colSpan={5}>{t('common.unavailable')}</td>
          </tr>
          const { counts, coverage } = support
          const pending = coverage.eligible - coverage.judged - counts.needs_review
          return <tr key={arm.arm_code}>
            <th scope="row">{arm.arm_code}</th>
            <td data-label={m('supportEligible')}>{coverage.eligible} / {arm.queries}</td>
            <td data-label={m('supportRate')} data-ratio={m('supportRatio')}>
              <strong>{coverage.judged ? percent(coverage.supported_rate) : m('notApplicable')}</strong>
              <small>{counts.supported} / {coverage.judged}</small>
            </td>
            <td data-label={m('supportUncertain')}>{counts.needs_review}</td>
            <td data-label={m('supportPending')}>{pending}</td>
            <td data-label={m('supportUnavailable')}>{arm.queries - coverage.eligible}
              {Object.entries(coverage.unavailable_reasons).map(([reason, count]) =>
                <small key={reason}>{code(reason)} · {count}</small>)}
            </td>
          </tr>
        })}</tbody>
      </table>
    </div>
  </>
}

function Evidence({ version, arms }: { version: Report['version']; arms: Arm[] }) {
  const { m, t, percent } = useCopy()
  const current = hasEvidenceCounts(version)
  if (!current && version !== 'managed-report/2') return null
  const unknown = t('common.unknown')
  const ratio = (value: number | null | undefined, numerator?: number, denominator?: number) => <>
    <strong>{denominator === 0 && value == null ? m('notApplicable') : percent(value, 6)}</strong>
    <small>{numerator ?? unknown} / {denominator ?? unknown}</small>
  </>
  return <>
    <h3>{m('contextEvidence')}</h3>
    <p className="muted">{m(current ? 'evidenceRule' : 'historicalEvidence')}</p>
    <div className="table-scroll evidence-wrap" role="region" tabIndex={0} aria-label={m('contextEvidence')}>
      <table className="evidence-table">
        <thead><tr>
          <th>{m('arm')}</th>
          <th>{m('observationRate')}<small>{m('observedRatio')}</small></th>
          {current && <>
            <th>{m('completeRate')}<small>{m('completeRatio')}</small></th>
            <th>{m('partialEvidence')}</th><th>{m('missingEvidence')}</th><th>{m('unobservedEvidence')}</th>
          </>}
        </tr></thead>
        <tbody>{arms.map(arm => <tr key={arm.arm_code}>
          <th scope="row">{arm.arm_code} {arm.primary && <small>{m('primary')}</small>}</th>
          <td data-label={m('observationRate')} data-ratio={m('observedRatio')}>
            {ratio(current ? arm.evidence_observation_rate : arm.evidence_coverage, arm.evidence_observed, arm.answerable)}
          </td>
          {current && <>
            <td data-label={m('completeRate')} data-ratio={m('completeRatio')}>
              {ratio(arm.evidence_complete_rate, arm.evidence_complete, arm.evidence_observed)}
            </td>
            <td data-label={m('partialEvidence')}>{arm.evidence_partial ?? unknown}</td>
            <td data-label={m('missingEvidence')}>{arm.evidence_missing ?? unknown}</td>
            <td data-label={m('unobservedEvidence')}>{arm.evidence_unavailable ?? unknown}
              {evidenceReasons.map(reason => {
                const count = arm.evidence_unavailable_reasons?.[reason]
                return count != null && <small key={reason}>{m(`reason.${reason}`)} · {count}</small>
              })}
            </td>
          </>}
        </tr>)}</tbody>
      </table>
    </div>
  </>
}

function Comparison({ report, domain }: { report: Report; domain: Domain }) {
  const { t, m, percent, points, code, formatNumber } = useCopy()
  const unavailable = t('common.unavailable')
  const unknown = t('common.unknown')
  const inference = domain.inference
  const plan = inconsistent(report.inference) ? undefined : report.inference
  const current = hasEvidenceCounts(report.version)
  return <>
    {current && <p className="document-scope">
      <span>{m('docs')} <b>{domain.documents}</b></span>
      <span>{m('applicable')} <b>{domain.primary_documents ?? unknown}</b></span>
      <span>{m('refusalOnly')} <b>{domain.refusal_only_documents ?? unknown}</b></span>
      <small>{m('documentRule')}</small>
    </p>}
    <div className="stats">
      <div><small>{m('delta')}</small><strong>{points(domain.delta)}</strong></div>
      <div><small>{m('paired')}</small><strong>{domain.paired} / {domain.planned ?? unknown}</strong></div>
      <div><small>{m('missing')}</small><strong>{domain.missing}</strong></div>
      <div><small>{m('outcomes')}</small><strong>{domain.wins} / {domain.ties} / {domain.losses}</strong></div>
    </div>
    <div className="analysis">
      <div>
        <h3>{m('estimate')}</h3>
        {inference && plan ? <>
          <Effect method={plan.method} effect={inference.effect} status={inference.status} />
          {inference.reasons.length > 0 && <p className="explain">{inference.reasons.map(code).join(' · ')}</p>}
          <dl>
            <dt>{m('completeDocs')}</dt><dd>{inference.complete_documents} / {inference.minimum_documents ?? unknown}</dd>
            <dt>{m('threshold')}</dt><dd>{points(inference.minimum_gain, 6)}</dd>
            <dt>{m('floor')}</dt><dd>{percent(current
              ? inference.minimum_evidence_observation_rate : inference.evidence_coverage, 6)}</dd>
            <dt>{m('interval')} {plan.confidence_level != null && percent(plan.confidence_level)}</dt>
            <dd>{inference.lower != null && inference.upper != null
              ? `[${points(inference.lower, 6)}, ${points(inference.upper, 6)}]` : unavailable}</dd>
            <dt>p</dt><dd>{inference.p_value ?? unavailable}</dd>
            <dt>Holm · p</dt><dd>{inference.adjusted_p_value ?? unavailable}</dd>
          </dl>
        </> : <p>{unavailable}</p>}
      </div>
      <Plot report={report} domain={domain} />
    </div>
    <div className="table-scroll">
      <table>
        <thead><tr>
          <th>{m('arm')}</th><th>{m('pass')}</th><th>{m('rowCount')}</th><th>{m('refusals')}</th>
          <th>{m('tokens')}</th><th>{m('tokensTotal')}</th><th>{m('failures')}</th>
          <th>{m('review')}</th><th>{m('unavailable')}</th>
        </tr></thead>
        <tbody>{domain.arms.map(item => <tr key={item.arm_code}>
          <th scope="row">{item.arm_code} {item.primary && <small>{m('primary')}</small>}</th>
          <td>{percent(item.pass_rate)}</td><td>{item.correct} / {item.judged} / {item.answerable}</td>
          <td>{item.correct_refusals} / {item.unanswerable}</td>
          <td>{item.tokens_per_query == null ? unknown : formatNumber(item.tokens_per_query)}</td>
          <td>{item.query_tokens == null ? unknown : formatNumber(item.query_tokens)}</td>
          <td>{item.failed ?? unavailable}</td><td>{item.needs_review ?? unavailable}</td><td>{item.unavailable ?? unavailable}</td>
        </tr>)}</tbody>
      </table>
    </div>
    <Evidence arms={domain.arms} version={report.version} />
    {report.version === 'managed-report/4' && <Support arms={domain.arms} />}
    <details>
      <summary><Fingerprint size={17} />{m('identities')}</summary>
      <dl className="identities">
        <dt>{m('version')}</dt><dd><Reference value={report.report_digest} /></dd>
        <dt>{m('registration')}</dt><dd><Reference value={report.registration_id} /></dd>
        {plan && <><dt>{m('method')}</dt><dd>
          {[report.protocol_version, plan.method, plan.primary_test, plan.correction, plan.interval]
            .filter(value => value != null).join(' · ') || unavailable}
        </dd>
          <dt>{m('plan.resamples')}</dt><dd>{plan.resamples ?? unavailable}</dd>
          <dt>{m('plan.bootstrap')}</dt><dd>{plan.seed ?? unavailable}</dd>
        </>}
      </dl>
      {domain.arms.map(arm => <div key={arm.arm_code}>
        <strong>{arm.arm_code} · {arm.adapter_id ?? unknown}</strong>
        <dl className="identities">
          <dt>{m('config')}</dt><dd><Reference value={arm.config_digest} /></dd>
          <dt>Worker</dt><dd><Reference value={arm.worker_identity_digest} /></dd>
        </dl>
      </div>)}
    </details>
  </>
}

type DocumentResult = NonNullable<Domain['document_results']>[number]
const matchesDocument = (doc: DocumentResult, query: string) =>
  doc.member_id.toLowerCase().includes(query) || doc.arms.some(arm => arm.run_id.toLowerCase().includes(query))

function DetailTables({ domain, current }: { domain: Domain; current: boolean }) {
  const { m, code, percent, points, t } = useCopy()
  const info = domain.attribution
  return <>
    <details>
      <summary><Files size={17} />{m('byDoc')} · {domain.documents}</summary>
      {domain.document_results?.length ? <ReportRows kind="byDoc" rows={domain.document_results} matches={matchesDocument}>
        {page => <div className="table-scroll" role="region" tabIndex={0} aria-label={m('byDoc')}><table>
        <thead><tr>
          <th>{m('docs')}</th><th>{m('answerableQuestions')}</th><th>{m('paired')}</th><th>{m('missing')}</th>
          <th>{m('delta')}</th>{domain.arms.map(a => <th key={a.arm_code}>{a.arm_code} · {m('pass')}
            <small>{m('rowCount')}</small><small>{m('refusals')}</small></th>)}
        </tr></thead>
        <tbody>{page.map(doc => <tr key={doc.member_id}>
          <th scope="row" title={doc.member_id}>{shortId(doc.member_id)}
            {current && doc.planned === 0 && <small>{m('refusalOnly')}</small>}
          </th><td>{doc.questions}</td>
          <td>{doc.paired} / {doc.planned}</td><td>{doc.missing}</td>
          <td>{current && doc.planned === 0 ? m('notApplicable') : points(doc.delta)}</td>
          {domain.arms.map(target => {
            const arm = doc.arms.find(item => item.arm_code === target.arm_code)
            return <td key={target.arm_code} title={arm?.run_id}>{percent(arm?.pass_rate)}
              {arm && <><small>{arm.correct} / {arm.judged} / {arm.answerable}</small>
                <small>{arm.correct_refusals} / {arm.unanswerable}</small></>}</td>
          })}
        </tr>)}</tbody>
      </table></div>}</ReportRows> : <p>{t('common.unavailable')}</p>}
    </details>
    <details>
      <summary><Waypoints size={17} />{m('stageComparison')} · {info ? code(info.scope) : t('common.unavailable')}</summary>
      {info && <>
        <p>{m('upstream')} {info.upstream_differences} · {m('unverified')} {info.unverified_control} · {m('unavailable')} {info.unavailable}</p>
        <p>{m('lessLoss')} {info.less_context_loss} · {m('moreLoss')} {info.more_context_loss}</p>
        <div className="table-scroll"><table>
          <thead><tr><th>{m('stage')}</th><th>{m('matched')}</th><th>{m('changed')}</th><th>{m('unavailable')}</th></tr></thead>
          <tbody>{info.stages.map(stage => <tr key={stage.stage}>
            <th>{code(stage.stage)}</th><td>{stage.matched}</td><td>{stage.different}</td><td>{stage.unavailable}</td>
          </tr>)}</tbody>
        </table></div>
      </>}
    </details>
  </>
}

export function ReportView({ report, grant, onDenied }: {
  report: Report; grant: Disclosure; onDenied: (error?: unknown) => void
}) {
  const { m, code } = useCopy()
  const [index, choose] = useState(0)
  const domain = report.domains[index]
  return <article className="report">
    <div className="heading"><h2>{m('results')}</h2></div>
    <div className="tags">
      <b>{m('status')} · {code(report.classification)}</b>
      {report.inference && <span>{code(report.inference.data_kind)}</span>}
      {report.version ? <>
        <span>{m('eligibility')} · {m(report.comparison_eligible ? 'eligible' : 'notEligible')}</span>
        <span>{m('metering')} · {m(report.metering_complete ? 'complete' : 'incomplete')}</span>
      </> : <span>{m('history')}</span>}
    </div>
    {inconsistent(report.inference) ? <p className="notice warning" role="alert">{m('methodMismatch')}</p>
      : report.inference && <>
        <Effect method={report.inference.method} effect={report.inference.effect} />
        {report.inference.method && <p className="muted">
          {m(report.inference.method === 'document-bootstrap/2' ? 'guarded' : 'legacyInference')}
        </p>}
      </>}
    <nav className="domains" aria-label={m('domain')}>
      {report.domains.map((item, i) => <button type="button" key={item.domain} aria-pressed={index === i}
        onClick={() => choose(i)}>{item.domain}<small>{item.documents} {m('docs')}</small></button>)}
    </nav>
    {domain && <div key={domain.domain}>
      <Comparison report={report} domain={domain} />
      <DetailTables domain={domain} current={hasEvidenceCounts(report.version)} />
      <Cases report={report} domain={domain.domain} grant={grant} onDenied={onDenied} />
    </div>}
  </article>
}
