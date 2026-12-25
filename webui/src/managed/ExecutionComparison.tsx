import { useCallback, useState } from 'react'
import { Columns2, Fingerprint } from 'lucide-react'
import { api } from './client'
import { projectExecution, type Execution } from './comparison'
import { Notice, Reference, shortId, useCopy, useRead } from './shared'
import type { Study, StudySnapshot } from './types'

const sections = {
  targets: ['system_id', 'system_version', 'adapter_id', 'adapter_version', 'context_policy', 'query_mode',
    'generation_model', 'embedding_model', 'seed', 'repetitions', 'answer_scorer_version'],
  settings: ['embedding_dimension', 'warmup_queries', 'formal_latency', 'index', 'metering', 'temperature',
    'retrieval_candidate_k', 'final_context_k', 'max_context_tokens'],
  pins: ['config_digest', 'system_digest', 'worker_identity_digest', 'comparison_digest', 'model_lock_digest',
    'scorer_digest', 'deployment_digest', 'target_source_digest'],
} as const

function Matrix({ plan, section }: { plan: Execution; section: keyof typeof sections }) {
  const { m } = useCopy()
  const version = plan.treatment === 'system.system_config_digest'
  const varies = (field: string) => version ? ['system_version', 'system_digest'].includes(field)
    : field === 'context_policy' && plan.treatment === 'adapter.context_policy'
  const rows = sections[section]
  const title = m(`plan.${section}`)
  const missing = <span className="muted">{m('plan.missing')}</span>
  return <div className="table-scroll plan-matrix" role="region" tabIndex={0} aria-label={title}>
    <table aria-label={title}>
      <thead><tr>
        <th scope="col">{m('arm')}</th>
        {plan.arms.map(arm => <th key={arm.code} scope="col">{arm.code}
          <small>{arm.role ? m(arm.role === 'baseline' ? 'plan.baseline'
            : arm.role === 'candidate' ? 'plan.candidate' : 'plan.reference') : missing}</small>
        </th>)}
      </tr></thead>
      <tbody>{rows.map(field => <tr key={field}>
        <th scope="row" className={varies(field) ? 'variable' : ''}>{m(`plan.${field}`)}</th>
        {plan.arms.map(arm => {
          const value = arm[field]
          return <td key={arm.code} className={varies(field) && plan.pair.includes(arm.code) ? 'variable' : ''}>
            {value == null ? missing : typeof value === 'boolean' ? m(value ? 'plan.yes' : 'plan.no')
              : <code>{value}</code>}
          </td>
        })}
      </tr>)}</tbody>
    </table>
  </div>
}

function Domains({ plan }: { plan: Execution }) {
  const { m, percent, points } = useCopy()
  const missing = m('plan.missing')
  return <>
    <h4>{m('plan.scope')}</h4>
    {plan.suites.length ? <>
      <p className="muted">{m('plan.familyRule')} {m('plan.observationRule')}</p>
      <div className="table-scroll">
        <table aria-label={m('plan.scope')} className="plan-suites">
          <thead><tr>
            <th>{m('domain')}</th><th>{m('plan.families')}</th><th>{m('threshold')}</th>
            <th>{m('floor')}</th><th>{m('plan.data')}</th><th>{m('quota')}</th>
          </tr></thead>
          {plan.totals.map(({ domain, families, primary, refusalOnly, minimum, insufficient,
            members, gain, minimumObservation }, group) => <tbody key={group}>
            {members.map((suite, i) => <tr key={i}>
              {i === 0 && <>
                <th scope="rowgroup" rowSpan={members.length}>{domain ?? missing}
                  {members.length === 1 && <small>{m('plan.revision')} {suite.revision ?? missing}</small>}
                </th>
                <td rowSpan={members.length}>
                  <strong>{primary ?? missing} / {minimum ?? missing}</strong>
                  <small>{m('plan.total')} {families ?? missing} · {m('refusalOnly')} {refusalOnly ?? missing}</small>
                  {insufficient && <small className="explain">{m('plan.insufficient')}</small>}
                </td>
                <td rowSpan={members.length}>{points(gain, 6)}</td>
                <td rowSpan={members.length}>{percent(minimumObservation, 6)}</td>
              </>}
              <td>{suite.source ?? missing}
                {members.length > 1 && <>
                  <small>{suite.id ? shortId(suite.id) : missing} · {m('plan.revision')} {suite.revision ?? missing}</small>
                  <small>{m('plan.contribution')} · {suite.families ?? missing}</small>
                  <small>{m('applicable')} {suite.primary ?? missing} · {m('refusalOnly')} {suite.refusalOnly ?? missing}</small>
                </>}
                <small>{m('plan.synthetic')} · {suite.synthetic == null
                  ? missing : m(suite.synthetic ? 'plan.yes' : 'plan.no')}</small>
              </td>
              <td>{suite.left ?? missing}</td>
            </tr>)}
          </tbody>)}
        </table>
      </div>
      <details>
        <summary>{m('plan.batches')}</summary>
        {plan.suites.map((suite, i) => <dl key={i} className="identities">
          <dt>{suite.domain ?? missing}</dt><dd><Reference value={suite.id ?? missing} /></dd>
          <dt>{m('plan.batch')}</dt><dd><Reference value={suite.batch ?? missing} /></dd>
        </dl>)}
      </details>
    </> : <p>{missing}</p>}
  </>
}

export function PlanConflict({ reason }: { reason: NonNullable<StudySnapshot['start_conflict']> }) {
  const { m } = useCopy()
  const text = reason === 'INVALID_INFERENCE_PLAN' ? m('plan.inferenceConflict')
    : reason === 'PROTOCOL_DRIFT' ? m('plan.protocolConflict') : m('plan.registrationConflict')
  return <p className="notice warning" role="alert">{text} <code>{reason}</code></p>
}

export function ExecutionComparison({ plan }: { plan: Execution }) {
  const { m, code, percent } = useCopy()
  const missing = m('plan.missing')
  const identity = <>
    <div className="heading"><Columns2 size={19} /><h3>{m('plan.targets')}</h3>
      <b>{m('plan.current')} · {plan.classification ? code(plan.classification) : missing}</b>
    </div>
    <p>{m('plan.design')} · {plan.design ? code(plan.design) : missing}</p>
    {plan.design === 'CONFIRMATORY' && plan.classification === 'EXPLORATORY'
      && <p className="explain">{m('plan.downgrade')}</p>}
    <small>{m('plan.digest')}</small>{' '}<Reference value={plan.digest ?? missing} />
  </>
  if (!plan.supported) return <section className="plan">
    {identity}
    {plan.startConflict ? <PlanConflict reason={plan.startConflict} />
      : <p className="notice warning" role="alert">{m('plan.unsupported')}</p>}
  </section>
  return <section className="plan">
    {identity}
    {plan.conflict && <p className="notice warning" role="alert">{m('plan.conflict')}</p>}
    <div className="stats">
      <div><small>{m('plan.runs')}</small><strong>{plan.runs ?? missing}</strong></div>
      <div><small>{m('queries')}</small><strong>{plan.queries ?? missing}</strong></div>
      <div><small>{m('prepare')}</small><strong>{plan.preparations ?? missing}</strong></div>
      <div><small>{m('plan.bootstrap')}</small><strong>{plan.bootstrapSeed ?? missing}</strong></div>
    </div>
    <dl className="identities">
      <dt>{m('plan.protocol')}</dt><dd>{plan.protocol ?? missing} · {plan.pair.length
        ? plan.pair.map(value => value ?? missing).join(' → ') : missing}</dd>
      <dt>{m('plan.varies')}</dt><dd>{plan.treatment
        ? <strong>{m(plan.treatment === 'adapter.context_policy' ? 'plan.context_policy' : 'plan.system_version')}
          {' · '}<code>{plan.treatment}</code></strong> : missing}</dd>
      <dt>{m('plan.fixed')}</dt><dd>{plan.controls.length
        ? plan.controls.map(item => item ? code('control.' + item) : missing).join(' · ') : missing}</dd>
    </dl>
    {plan.arms.length > 0 && <>
      <p className="muted">{m('plan.seedRule')}</p>
      <Matrix plan={plan} section="targets" />
    </>}
    <Domains plan={plan} />
    {plan.arms.length > 0 && <details>
      <summary>{m('plan.settings')}</summary>
      <Matrix plan={plan} section="settings" />
    </details>}
    <details>
      <summary><Fingerprint size={17} />{m('plan.pins')}</summary>
      {plan.arms.length > 0 ? <Matrix plan={plan} section="pins" /> : <p>{missing}</p>}
    </details>
    <details>
      <summary>{m('execution')} · {m('method')}</summary>
      <dl className="identities">
        <dt>{m('plan.sharing')}</dt><dd>{plan.sharing == null ? missing : m(plan.sharing ? 'plan.yes' : 'plan.no')}</dd>
        <dt>{m('plan.concurrency')}</dt><dd>{plan.concurrency ?? missing}</dd>
        <dt>{m('plan.failure')}</dt><dd>{plan.failure ?? missing}</dd>
        <dt>{m('plan.allowed')}</dt><dd>{plan.allowedModels.map(name => name ?? missing).join(' · ') || missing}</dd>
        <dt>{m('plan.metric')}</dt><dd>{plan.metric ?? missing} · {plan.scoring ?? missing}</dd>
        <dt>{m('plan.data')}</dt><dd>{plan.data ? code(plan.data) : missing}</dd>
        <dt>{m('estimate')}</dt><dd>{plan.method ?? missing} · {plan.correction ?? missing}</dd>
        <dt>{m('plan.confidence')}</dt><dd>{percent(plan.confidence)}</dd>
        <dt>{m('plan.resamples')}</dt><dd>{plan.resamples ?? missing}</dd>
        <dt>{m('plan.bootstrap')}</dt><dd>{plan.bootstrapSeed ?? missing}</dd>
      </dl>
    </details>
  </section>
}

function PreviewContents({ study }: { study: Study }) {
  const { study_id, owned } = study
  const load = useCallback((signal: AbortSignal) => api.preview({ study_id, owned }, signal), [study_id, owned])
  const { data, failed } = useRead(load)
  return data ? <ExecutionComparison plan={projectExecution(data)} /> : <Notice failed={failed} />
}

export function OwnerPreview({ study, progress }: { study: Study; progress: StudySnapshot }) {
  const { m } = useCopy()
  const [selected, setOpen] = useState<boolean>()
  if (study.owned !== true || study.study_id !== progress.study_id) return null
  const beforeStart = progress.status === 'PENDING' && progress.subscription_allowed
    && (progress.approval_status === 'UNREGISTERED' || progress.approval_status === 'PENDING' || progress.can_start)
  const open = selected ?? beforeStart
  return <details className="owner-preview" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{m('plan.preview')}</summary>
    {open && <PreviewContents study={study} />}
  </details>
}
