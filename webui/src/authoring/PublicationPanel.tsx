import { useEffect, useRef, useState } from 'react'
import { RefreshCw, ShieldCheck } from 'lucide-react'

import { api, ApiRequestError } from '../api'
import { Button } from '../components/primitives'
import { useLocale } from '../i18n/context'
import type { PublicationMember, PublicationPlan, PublicationRequest, PublishedAuthoringRelease } from '../types'
import './PublicationPanel.css'

interface PublicationProps {
  datasetId: string
  name: string
  version: string
  disabled: boolean
  onNameChange: (name: string) => void
  onVersionChange: (version: string) => void
  onBusy: (busy: boolean) => void
  onRegistered: (count: number) => Promise<void>
}

function usePublication({ datasetId, name, version, disabled, onBusy, onRegistered }: PublicationProps) {
  const { t } = useLocale()
  const [plan, setPlan] = useState<PublicationPlan | null>(null)
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set())
  const [confirmed, setConfirmed] = useState<ReadonlySet<string>>(new Set())
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const mounted = useRef(false)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  useEffect(() => {
    let active = true
    void api.authoringPublicationPlan(datasetId).then(value => {
      if (!active) return
      if (!isConsistent(value)) {
        setError(t('product.authoring.publicationInvalid'))
        return
      }
      setPlan(value)
      setSelected(new Set(value.eligible_case_ids))
      setConfirmed(new Set())
    }).catch(cause => {
      if (active) setError(cause instanceof Error ? cause.message : String(cause))
    })
    return () => { active = false }
  }, [datasetId, revision, t])

  function refresh() {
    setPlan(null)
    setError('')
    setRevision(value => value + 1)
  }

  const eligible = new Map(plan?.members.filter(member => member.eligible).map(member => [member.case_id, member]))
  const excluded = plan?.members.filter(member => !member.eligible) ?? []
  const ready = plan && selected.size > 0 && !disabled && name.trim() && version.trim() &&
    excluded.every(member => confirmed.has(member.case_id))

  function select(id: string) {
    if (!eligible.has(id)) return
    setSelected(toggle(selected, id))
    setConfirmed(new Set())
  }

  async function publish() {
    if (!plan || !ready) return
    onBusy(true)
    setError('')
    try {
      const request: PublicationRequest = {
        display_name: name.trim(), release_version: version.trim(),
        // Release management and independent review are separate roles.
        actor: 'local-release-manager', case_ids: [...selected].sort(), selection_digest: plan.selection_digest,
      }
      const result = await api.publishAuthoringFormalRelease(datasetId, request)
      if (!matchesRequest(result, datasetId, request)) {
        setPlan(null)
        setError(t('product.authoring.publicationMismatch'))
        return
      }
      if (mounted.current) await onRegistered(result.case_count)
    } catch (cause) {
      if (cause instanceof ApiRequestError && cause.status === 409) {
        setPlan(null)
        setError(t('product.authoring.publicationConflict') + ' ' + cause.message)
      } else setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      onBusy(false)
    }
  }

  return {
    plan, eligible, excluded, selected, confirmed, error,
    refresh, select, publish, ready,
    confirm: (id: string) => setConfirmed(toggle(confirmed, id)),
  }
}

export function PublicationPanel(props: PublicationProps) {
  const { t } = useLocale()
  const { name, version, disabled, onNameChange, onVersionChange } = props
  const { plan, eligible, excluded, selected, confirmed, error, refresh, select, confirm, publish, ready } = usePublication(props)
  return <section className="publication-panel publication-panel--direct">
    <header>
      <div><h4>{t('product.authoring.publishTitle')}</h4><small>{t('product.authoring.publishHint')}</small></div>
      <Button variant="quiet" disabled={disabled} onClick={refresh}>
        <RefreshCw size={14} />{t('product.authoring.publicationRefresh')}
      </Button>
    </header>
    {error && <p role="alert">{error}</p>}
    {!plan && !error && <p role="status">{t('product.authoring.publicationLoading')}</p>}
    {plan && <div className="publication-plan">
      <strong role="status">{t('product.authoring.publicationChosen', { selected: selected.size, total: plan.members.length })}</strong>
      {!eligible.size && <p>{t('product.authoring.noEligible')}</p>}
      {[...eligible.values()].map(member => <label key={member.case_id}>
        <input type="checkbox" value={member.case_id} checked={selected.has(member.case_id)} disabled={disabled} onChange={() => select(member.case_id)} />
        <span>{member.question} <code>{member.case_id}</code></span>
      </label>)}
      {excluded.map(member => <ExcludedQuestion key={member.case_id}
        member={member} eligible={eligible} selected={selected} disabled={disabled || !selected.size}
        confirmed={confirmed.has(member.case_id)} onConfirm={() => confirm(member.case_id)}
      />)}
    </div>}
    <div className="publication-controls publication-controls--direct">
      <label className="publication-version"><span>{t('product.authoring.datasetName')}</span>
        <input value={name} disabled={disabled} onChange={event => onNameChange(event.target.value)} />
      </label>
      <label className="publication-version"><span>{t('product.authoring.version')}</span>
        <input value={version} disabled={disabled} onChange={event => onVersionChange(event.target.value)} placeholder="1.0.0" />
      </label>
      <Button variant="primary" disabled={!ready} onClick={() => void publish()}><ShieldCheck size={15} />{t('product.authoring.publish')}</Button>
    </div>
  </section>
}

function matchesRequest(result: PublishedAuthoringRelease, datasetId: string, request: PublicationRequest) {
  const count = request.case_ids.length
  return result.dataset_id === datasetId && result.version === request.release_version &&
    result.case_count === count && result.gold_count === count &&
    Array.isArray(result.case_ids) && result.case_ids.length === count &&
    request.case_ids.every((id, index) => result.case_ids[index] === id)
}

function isConsistent({ selection_digest, eligible_case_ids, members }: PublicationPlan) {
  if (!/^[0-9a-f]{64}$/.test(selection_digest) || !Array.isArray(eligible_case_ids) || !Array.isArray(members)) return false
  const eligible = new Set(eligible_case_ids)
  if (eligible.size !== eligible_case_ids.length || eligible.size !== members.filter(item => item.eligible).length) return false
  if (new Set(members.map(item => item.case_id)).size !== members.length) return false
  return members.every(item => item.case_id && item.question && item.eligible === eligible.has(item.case_id) &&
    (item.eligible ? item.reason === null : ['superseded', 'missing_target', 'not_admitted'].includes(item.reason ?? '')) &&
    Array.isArray(item.replacement_case_ids) &&
    (item.replacement_case_ids.length === 0 || item.successor_target_id) &&
    new Set(item.replacement_case_ids).size === item.replacement_case_ids.length &&
    item.replacement_case_ids.every(id => eligible.has(id)))
}

function toggle(values: ReadonlySet<string>, id: string) {
  const next = new Set(values)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  return next
}

function ExcludedQuestion({ member, eligible, selected, disabled, confirmed, onConfirm }: {
  member: PublicationMember
  eligible: Map<string, PublicationMember>
  selected: ReadonlySet<string>
  disabled: boolean
  confirmed: boolean
  onConfirm: () => void
}) {
  const { t } = useLocale()
  const reason = member.reason === 'superseded' ? t('product.authoring.superseded')
    : member.reason === 'missing_target' ? t('product.authoring.missingTarget') : t('product.authoring.notAdmitted')
  const replacing = member.replacement_case_ids.some(id => selected.has(id))
  return <article>
    <label><input type="checkbox" disabled checked={false} value={member.case_id} />
      <span>{member.question} <code>{member.case_id}</code></span>
    </label>
    <p>{reason} · {member.target_id}
      {member.successor_target_id && <> → {t('product.authoring.successorTarget', { id: member.successor_target_id })}</>}
    </p>
    {member.successor_target_id && (member.replacement_case_ids.length
      ? <ul>{member.replacement_case_ids.map(id => <li key={id}>
        {selected.has(id) ? t('product.authoring.replacementSelected') : t('product.authoring.replacementUnselected')} · {eligible.get(id)?.question} <code>{id}</code>
      </li>)}</ul>
      : <p>{t('product.authoring.noReplacement')}</p>)}
    <label><input type="checkbox" disabled={disabled} checked={confirmed} onChange={onConfirm} />
      {replacing ? t('product.authoring.replaceConfirmed') : t('product.authoring.excludeConfirmed')}
    </label>
  </article>
}
