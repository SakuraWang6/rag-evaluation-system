import { useEffect, useState } from 'react'
import { FileSearch2, MapPin, Search, X } from 'lucide-react'
import { api, validGrant } from './client'
import { Notice, Reference, useCopy } from './shared'
import type { CaseDetail, Coordinate, Disclosure, Location, Report, Stage } from './types'

const stages: Stage[] = ['candidate', 'ranked', 'context']

function Sources({ locations }: { locations: Location[] }) {
  const { m, t } = useCopy()
  if (!locations.length) return <small>{m('source')} · {t('common.unavailable')}</small>
  return <div className="sources">{locations.map((location, index) => {
    const coordinates = [
      [m('paragraph'), location.paragraph_index], [m('table'), location.table_index],
      [m('row'), location.row_index], [m('column'), location.column_index],
      [m('body'), location.body_ordinal],
    ].filter(([, value]) => value != null).map(pair => pair.join(' '))
    const span = location.text_start == null ? null : [location.text_start, location.text_end].join('–')
    return <details key={index}>
      <summary><MapPin size={13} />{coordinates.join(' · ') || m('offset') + ' ' + span}</summary>
      <b>{m('source')}</b>
      <p>{[...coordinates, ...(span ? [m('offset') + ' ' + span] : [])].join(' / ')}</p>
      <code>{Object.entries(location).map(([key, value]) => key + '=' + value).join(' ')}</code>
    </details>
  })}</div>
}

export function CaseView({ detail }: { detail: CaseDetail }) {
  const { m, code, t } = useCopy()
  const { comparison } = detail
  return <article className="case">
    <div className="heading"><h3>{detail.case_id} · {detail.arm_code} / {detail.repetition}</h3>
      <b>{m('verdict')} · {code(detail.verdict)}</b></div>
    <Reference value={detail.run_id} />
    <div className="qa">
      <div><small>{m('question')}</small><p>{detail.question || t('common.unavailable')}</p></div>
      <div><small>{m('answer')}</small><p>{detail.answer ?? t('common.unavailable')}</p></div>
    </div>
    <p>{m('stageComparison')} · {comparison
      ? code(comparison.status) + ' · ' + m(comparison.shared_index_verified ? 'sharedIndex' : 'noIndex')
      : t('common.unavailable')}</p>
    <p className="muted">{m('coords')}</p>
    <div className="stages">
      {stages.map(name => {
        const stage = detail.stages?.find(item => item.stage === name)
        const alignment = comparison?.stages.find(item => item.stage === name)
        const positions = stage?.observation_status === 'observed' ? stage.positions : []
        return <section key={name}>
          <h4>{code(name)}</h4>
          {stage?.observation_status === 'observed'
            ? <small>{stage.item_count} · {stage.completeness}</small>
            : <small>{m('unavailable')}</small>}
          {alignment && <p>{code(alignment.status)}
            {alignment.first_difference != null && ' · ' + m('difference') + ' ' + alignment.first_difference}</p>}
          {positions.map((position, i) => <div className="position" key={i}>
            <small>{m('position')} {position.rank}</small><Sources locations={position.locations} />
          </div>)}
        </section>
      })}
    </div>
    {detail.evidence.map((item, i) => <blockquote key={i}>
      <small>{code('context')} · {m('position')} {item.rank}</small>
      <p>{item.snippet}</p><Sources locations={item.locations} />
    </blockquote>)}
  </article>
}

function Reader({ report, grant, row, onDenied }: {
  report: Report; grant: Disclosure; row: Coordinate; onDenied: () => void
}) {
  const [detail, set] = useState<CaseDetail>()
  useEffect(() => {
    const controller = new AbortController()
    api.inspect(report.study_id, grant, row, controller.signal).then(data => {
      if (controller.signal.aborted) return
      if (data.registration_id !== report.registration_id || !validGrant(grant)) return onDenied()
      set(data)
    }).catch(() => { if (!controller.signal.aborted) onDenied() })
    return () => controller.abort()
  }, [report, grant, row, onDenied])
  return detail && validGrant(grant) ? <CaseView detail={detail} /> : <Notice />
}

export function Cases({ domain, report, grant, onDenied }: {
  domain: string; report: Report; grant: Disclosure; onDenied: () => void
}) {
  const { m } = useCopy()
  const [filter, find] = useState('')
  const [shown, show] = useState(8)
  const [row, choose] = useState<Coordinate>()
  const items = report.case_index.filter(record => record.domain === domain
    && record.case_id.toLowerCase().includes(filter.toLowerCase().trim()))
  return <section className="cases">
    <div className="heading"><FileSearch2 size={19} /><h3>{m('evidence')}</h3></div>
    <label className="search"><Search size={16} />
      <input type="search" aria-label={m('filter')} autoComplete="off" spellCheck={false}
        placeholder={m('filter')} value={filter} onChange={e => {
          find(e.target.value); show(8); choose(undefined)
        }} />
    </label>
    {!row && <>
      {items.length === 0 ? <p>{m('empty')}</p> : <div className="case-list">
        {items.slice(0, shown).map((item, i) => <button key={i} type="button" onClick={() => choose(item)}>
          <span><b>{item.case_id}</b><small>{item.arm_code} · {m('repeat')} {item.repetition}</small></span>
          <span>{m('details')}</span>
        </button>)}
      </div>}
      {shown < items.length && <button type="button" onClick={() => show(shown + 16)}>{m('more')}</button>}
    </>}
    {row && <>
      <button type="button" onClick={() => choose(undefined)}><X size={14} />{m('evidence')}</button>
      <Reader report={report} grant={grant} row={row} onDenied={onDenied} />
    </>}
  </section>
}
