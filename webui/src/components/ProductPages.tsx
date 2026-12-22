import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Archive,
  BrainCircuit,
  CheckCircle2,
  ChevronRight,
  CircleAlert,
  Database,
  Gauge,
  Play,
  Plus,
  RefreshCw,
  ServerCog,
  ShieldCheck,
  Sparkles,
  Trash2,
} from 'lucide-react'
import { api, ApiRequestError } from '../api'
import {
  defaultSystemProfileKey,
  evaluationModelChoices,
  isEvaluationDraftRestorable,
  productSystemCheckMessageKey,
  productSystemCredentialEnvironmentKeys,
  productSystemCredentialPurpose,
  productSystemUnavailabilityMessageKey,
  type EvaluationModelChoice,
  type ProductSystemCheckId,
  type ProductSystemCheckStatus,
} from '../productFlow'
import type {
  EvaluationDraft,
  EvaluationDraftRequest,
  ExperimentSpec,
  FormalDatasetsResponse,
  LLMConfigRevision,
  LLMProviderConfig,
  LLMProviderKind,
  LLMStage,
  LLMStageBinding,
  ProductSystemDraftTestResult,
  ProductSystemSummary,
  SystemConnectionPayload,
  SystemProfile,
} from '../types'
import { useLocale } from '../i18n/context'
import { setNavigationGuard } from '../navigationGuard'
import type { MessageKey } from '../i18n'
import { ErrorBanner } from './feedback'
import { Button, DisclosureSection, Modal, SegmentedControl, StatusBadge, Surface } from './primitives'
import { PageHeader } from './AppShell'

export function OverviewPage({ formalDatasets, systems, runs, onNewEvaluation, onAddDataset, onAddSystem }: { formalDatasets: FormalDatasetsResponse; systems: ProductSystemSummary[]; runs: number; onNewEvaluation: () => void; onAddDataset: () => void; onAddSystem: () => void }) {
  const { t } = useLocale()
  // Only an immutable, runnable Benchmark Release can start a native evaluation.
  const datasetCount = formalDatasets.releases.length
  const datasetReady = formalDatasets.releases.some((release) => release.runnable)
  const systemReady = systems.length > 0
  const runtimeReady = systems.some((system) => system.readiness_current === true)
  const ready = datasetReady && systemReady && runtimeReady
  const nextAction = !datasetReady ? onAddDataset : !systemReady || !runtimeReady ? onAddSystem : onNewEvaluation
  const nextLabel = !datasetReady ? t('page.overview.uploadDataset') : !systemReady || !runtimeReady ? t('page.overview.addSystem') : t('page.overview.newEvaluation')
  return <>
    <PageHeader title={t('page.overview.title')} actions={<Button variant="primary" onClick={nextAction}><Sparkles size={16} /> {nextLabel}</Button>} />
    <div className="onboarding-grid">
      <Surface className="onboarding-card" tone="inset"><Database size={18} /><b>{t('page.overview.datasets')}</b><strong>{datasetCount}</strong></Surface>
      <Surface className="onboarding-card" tone="inset"><ServerCog size={18} /><b>{t('page.overview.systems')}</b><strong>{systems.length}</strong></Surface>
      <Surface className="onboarding-card" tone="inset"><Archive size={18} /><b>{t('page.overview.runs')}</b><strong>{runs}</strong></Surface>
    </div>
    <Surface className={ready ? 'onboarding-next onboarding-next--ready' : 'onboarding-next'}>
      {ready ? <CheckCircle2 size={20} /> : <CircleAlert size={20} />}<div><b>{ready ? t('page.overview.readyTitle') : t('page.overview.setupTitle')}</b></div><Button onClick={nextAction}>{nextLabel} <ChevronRight size={16} /></Button>
    </Surface>
    <Surface className="setup-checklist" tone="inset">
      <span className={datasetReady ? 'ready' : ''}>{datasetReady ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.datasetReady')}</b><small>{datasetReady ? t('page.overview.complete') : t('page.overview.required')}</small></span>
      <span className={systemReady ? 'ready' : ''}>{systemReady ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.systemReady')}</b><small>{systemReady ? t('page.overview.complete') : t('page.overview.required')}</small></span>
      <span className={runtimeReady ? 'ready' : ''}>{runtimeReady ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.runtimeReady')}</b><small>{runtimeReady ? t('page.overview.complete') : t('page.overview.testRequired')}</small></span>
      <span className={ready ? 'ready' : ''}>{ready ? <CheckCircle2 size={16} /> : <CircleAlert size={16} />}<b>{t('page.overview.runReady')}</b><small>{ready ? t('page.overview.complete') : t('page.overview.required')}</small></span>
    </Surface>
    <div className="onboarding-actions"><Button onClick={onAddDataset}>{t('page.overview.uploadDataset')}</Button><Button onClick={onAddSystem}>{t('page.overview.addSystem')}</Button><Button variant="primary" onClick={onNewEvaluation} disabled={!ready}>{t('page.overview.newEvaluation')}</Button></div>
  </>
}

function productSystemCredentialPurposeMessageKey(environmentKey: string): MessageKey {
  const keyByPurpose = {
    service_access: 'product.systems.serviceCredential',
    generation: 'product.systems.generationCredential',
    query_generation: 'product.systems.queryCredential',
    embedding: 'product.systems.embeddingCredential',
    other: 'product.systems.otherCredential',
  } as const
  return keyByPurpose[productSystemCredentialPurpose(environmentKey)]
}

function productSystemSecretOperationKey(systemId: string, environmentKey: string): string {
  return `${systemId}\u001f${environmentKey}`
}

export function SavedSystemCredentials({ system, busyKey, disabled, onRevoke }: {
  system: Pick<ProductSystemSummary, 'system_id' | 'display_name' | 'secret_keys'>
  busyKey: string
  disabled: boolean
  onRevoke: (environmentKey: string) => void
}) {
  const { t } = useLocale()
  const secretKeys = Array.from(new Set(system.secret_keys)).sort()
  return <section className="system-saved-credentials" aria-label={t('product.systems.savedCredentials')}>
    <div className="system-saved-credentials__heading">
      <b>{t('product.systems.savedCredentials')}</b>
      <small>{t('product.systems.savedCredentialsNote')}</small>
    </div>
    {secretKeys.length === 0
      ? <p className="system-saved-credentials__empty">{t('product.systems.noSavedCredentials')}</p>
      : <ul>{secretKeys.map((environmentKey) => {
        const purpose = t(productSystemCredentialPurposeMessageKey(environmentKey))
        const operationKey = productSystemSecretOperationKey(system.system_id, environmentKey)
        const isRevoking = busyKey === operationKey
        return <li key={environmentKey}>
          <div><span>{purpose}</span><small>{t('product.systems.savedCredentialHidden')}</small></div>
          <Button
            variant="quiet"
            className="button--danger"
            aria-label={t('product.systems.revokeSecretAria', { name: system.display_name, purpose })}
            disabled={disabled}
            onClick={() => onRevoke(environmentKey)}
          ><Trash2 size={13} />{isRevoking ? t('product.systems.revokingSecret') : t('product.systems.revokeSecret')}</Button>
        </li>
      })}</ul>}
  </section>
}

export function ProductSystemsPage({ onChanged }: { onChanged?: () => Promise<void> }) {
  const { t } = useLocale()
  const [profiles, setProfiles] = useState<SystemProfile[]>([])
  const [systems, setSystems] = useState<ProductSystemSummary[]>([])
  const [selected, setSelected] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [provider, setProvider] = useState<'local' | 'docker'>('local')
  const [connectionMode, setConnectionMode] = useState<'managed_worker' | 'direct_service'>('managed_worker')
  const [serviceUrl, setServiceUrl] = useState('http://127.0.0.1:9621')
  const [secretKey, setSecretKey] = useState('')
  const [secretValue, setSecretValue] = useState('')
  const [message, setMessage] = useState('')
  const [messageTone, setMessageTone] = useState<'success' | 'error'>('success')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [testingId, setTestingId] = useState('')
  const [revokingSecret, setRevokingSecret] = useState('')
  const [draftTestResult, setDraftTestResult] = useState<ProductSystemDraftTestResult | null>(null)
  const systemFormBusy = saving || Boolean(testingId) || Boolean(revokingSecret)
  const refresh = async () => { try { const [nextProfiles, nextSystems] = await Promise.all([api.profiles(), api.productSystems()]); setProfiles(nextProfiles); setSystems(nextSystems); setSelected((current) => nextProfiles.some((profile) => `${profile.profile_id}@${profile.profile_version}` === current) ? current : defaultSystemProfileKey(nextProfiles, nextSystems)) } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) } }
  useEffect(() => { void refresh() }, [])
  const visibleProfiles = useMemo(() => {
    const configuredKeys = new Set(systems.map((item) => `${item.profile_id}@${item.profile_version}`))
    const grouped = new Map<string, SystemProfile[]>()
    profiles.forEach((item) => grouped.set(item.profile_id, [...(grouped.get(item.profile_id) ?? []), item]))
    const latestKeys = new Set([...grouped.values()].flatMap((items) => {
      const declared = items.filter((item) => item.is_latest === true)
      return (declared.length ? declared : items.filter((item) => `${item.profile_id}@${item.profile_version}` === defaultSystemProfileKey(items, [])))
        .map((item) => `${item.profile_id}@${item.profile_version}`)
    }))
    return profiles.filter((item) => latestKeys.has(`${item.profile_id}@${item.profile_version}`) || configuredKeys.has(`${item.profile_id}@${item.profile_version}`))
  }, [profiles, systems])
  const latestProfileKeys = useMemo(() => new Set(visibleProfiles.filter((item) => item.is_latest === true || `${item.profile_id}@${item.profile_version}` === defaultSystemProfileKey(profiles.filter((candidate) => candidate.profile_id === item.profile_id), [])).map((item) => `${item.profile_id}@${item.profile_version}`)), [profiles, visibleProfiles])
  const profile = profiles.find((item) => `${item.profile_id}@${item.profile_version}` === selected)
  const configuredProfile = systems.find((item) => item.system_id === profile?.system_id && item.profile_id === profile.profile_id && item.profile_version === profile.profile_version)
  const baselineDisplayName = configuredProfile?.display_name ?? profile?.display_name ?? ''
  const baselineProvider = configuredProfile?.execution_provider ?? 'local'
  const baselineConnectionMode = configuredProfile?.connection_mode ?? 'managed_worker'
  const baselineServiceUrl = configuredProfile?.service_url ?? 'http://127.0.0.1:9621'
  const systemDraftDirty = Boolean(
    secretKey || secretValue ||
    displayName !== baselineDisplayName ||
    provider !== baselineProvider ||
    connectionMode !== baselineConnectionMode ||
    serviceUrl !== baselineServiceUrl
  )
  useEffect(() => {
    setNavigationGuard(systemDraftDirty ? t('product.systems.unsavedLeaveConfirm') : null)
    const preventUnload = (event: BeforeUnloadEvent) => {
      if (!systemDraftDirty) return
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', preventUnload)
    return () => {
      window.removeEventListener('beforeunload', preventUnload)
      setNavigationGuard(null)
    }
  }, [systemDraftDirty, t])
  useEffect(() => { if (profile) setDisplayName(profile.display_name) }, [profile?.profile_id, profile?.profile_version])
  useEffect(() => {
    const configured = systems.find((item) => item.system_id === profile?.system_id && item.profile_id === profile.profile_id && item.profile_version === profile.profile_version)
    setProvider(configured?.execution_provider ?? 'local')
    setConnectionMode(configured?.connection_mode ?? 'managed_worker')
    setServiceUrl(configured?.service_url ?? 'http://127.0.0.1:9621')
    if (configured) setDisplayName(configured.display_name)
  }, [profile?.system_id, profile?.profile_id, profile?.profile_version, systems])
  useEffect(() => { setDraftTestResult(null) }, [selected, displayName, provider, connectionMode, serviceUrl, secretKey, secretValue])
  const selectProfile = (value: string) => {
    if (systemDraftDirty && !window.confirm(t('product.systems.unsavedLeaveConfirm'))) return
    setSelected(value)
    setSecretKey('')
    setSecretValue('')
    if (!profiles.find((item) => `${item.profile_id}@${item.profile_version}` === value)?.direct_service_supported) {
      setConnectionMode('managed_worker')
      setServiceUrl('http://127.0.0.1:9621')
    }
    setDraftTestResult(null)
    setMessage('')
    setError('')
  }
  const connectionPayload = (): SystemConnectionPayload | null => profile ? { system_id: profile.system_id, display_name: displayName || profile.display_name, profile_id: profile.profile_id, profile_version: profile.profile_version, execution_provider: connectionMode === 'direct_service' ? 'local' : provider, connection_mode: connectionMode, service_url: connectionMode === 'direct_service' ? serviceUrl.trim() : null, logical_endpoint_ref: profile.default_logical_endpoint } : null
  const systemMutationError = (cause: unknown) => cause instanceof ApiRequestError && cause.status === 409
    ? t('product.systems.concurrentConflict')
    : cause instanceof Error ? cause.message : String(cause)
  const save = async () => {
    if (systemFormBusy) return
    const connection = connectionPayload()
    if (!connection) return
    if (Boolean(secretKey) !== Boolean(secretValue.trim())) {
      setError(t('product.systems.credentialPairRequired'))
      return
    }
    setSaving(true)
    try { await api.saveProductSystem(connection, secretKey && secretValue ? { [secretKey]: secretValue } : {}, configuredProfile?.updated_at ?? null); setSecretKey(''); setSecretValue(''); setDraftTestResult(null); setMessageTone('success'); setMessage(t('product.systems.saved')); setError(''); await Promise.all([refresh(), onChanged?.()]) } catch (cause) { if (cause instanceof ApiRequestError && cause.status === 409) { setMessageTone('error'); setMessage(t('product.systems.concurrentConflict')); setError(''); await refresh() } else setError(systemMutationError(cause)) }
    finally { setSaving(false) }
  }
  const testDraft = async () => { if (systemFormBusy) return; const connection = connectionPayload(); const confirmMessage = connectionMode === 'direct_service' ? t('product.systems.directTestInvocationConfirm') : t('product.systems.testInvocationConfirm'); if (!connection || !window.confirm(confirmMessage)) return; if (Boolean(secretKey) !== Boolean(secretValue.trim())) { setError(t('product.systems.credentialPairRequired')); return } setTestingId('draft'); try { const value = await api.testProductSystemDraft(connection, secretKey && secretValue ? { [secretKey]: secretValue } : {}); setDraftTestResult(value); setMessageTone(value.status === 'passed' ? 'success' : 'error'); setMessage(value.status === 'passed' ? t('product.systems.draftTestPassed') : t('product.systems.draftTestFailed')); setError('') } catch (cause) { setDraftTestResult(null); setError(cause instanceof Error ? cause.message : String(cause)) } finally { setTestingId('') } }
  const testSaved = async (item: ProductSystemSummary) => {
    if (systemFormBusy) return
    if (!item.profile_available) {
      setMessageTone('error')
      setMessage(t('product.systems.profileUnavailableAction'))
      return
    }
    if (!window.confirm(t(item.connection_mode === 'direct_service' ? 'product.systems.directTestInvocationConfirm' : 'product.systems.testInvocationConfirm'))) return
    setTestingId(item.system_id)
    try { const value = await api.testProductSystem(item.system_id); setMessageTone(value.status === 'passed' ? 'success' : 'error'); setMessage(value.status === 'passed' ? t('product.systems.savedTestPassed') : t('product.systems.savedTestFailed')); setError(''); await Promise.all([refresh(), onChanged?.()]) } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)); await Promise.all([refresh(), onChanged?.()]) }
    finally { setTestingId('') }
  }
  const remove = async (item: ProductSystemSummary) => {
    if (systemFormBusy) return
    if (!window.confirm(t('product.systems.deleteConfirm', { name: item.display_name }))) return
    try { await api.deleteProductSystem(item.system_id, item.updated_at); setMessageTone('success'); setMessage(t('product.systems.deleted')); setError(''); await Promise.all([refresh(), onChanged?.()]) }
    catch (cause) { if (cause instanceof ApiRequestError && cause.status === 409) { setMessageTone('error'); setMessage(t('product.systems.concurrentConflict')); setError('') } else setError(systemMutationError(cause)); await Promise.all([refresh(), onChanged?.()]) }
  }
  const draftChecks = draftTestResult ? [
    { id: 'worker', label: connectionMode === 'direct_service' ? t('product.systems.bridgeWorkerCheck') : t('product.systems.workerCheck'), ...draftTestResult.worker },
    { id: 'generation_model', label: connectionMode === 'direct_service' ? t('product.systems.externalServiceCheck') : t('product.systems.generationModelCheck'), ...draftTestResult.model },
    { id: 'embedding_model', label: connectionMode === 'direct_service' ? t('product.systems.provenanceBoundaryCheck') : t('product.systems.embeddingModelCheck'), ...draftTestResult.embedding },
  ].map((check) => {
    const key = productSystemCheckMessageKey(connectionMode, check.id as ProductSystemCheckId, check.status as ProductSystemCheckStatus)
    return { ...check, message: key ? t(key) : check.message }
  }) : []
  const credentialPurposeLabel = (environmentKey: string) => t(productSystemCredentialPurposeMessageKey(environmentKey))
  const credentialOptions = (connectionMode === 'direct_service'
    ? [profile?.direct_service_credential_key].filter((value): value is string => Boolean(value))
    : [...productSystemCredentialEnvironmentKeys])
    .map((value) => ({ value, label: credentialPurposeLabel(value) }))
  const revokeSecret = async (item: ProductSystemSummary, environmentKey: string) => {
    if (systemFormBusy) return
    const purpose = credentialPurposeLabel(environmentKey)
    if (!window.confirm(t('product.systems.revokeSecretConfirm', { name: item.display_name, purpose }))) return
    const operationKey = productSystemSecretOperationKey(item.system_id, environmentKey)
    setRevokingSecret(operationKey)
    setMessage('')
    setError('')
    try {
      const updated = await api.removeProductSystemSecret(item.system_id, environmentKey, item.updated_at)
      setSystems((current) => current.map((system) => system.system_id === updated.system_id ? updated : system))
      setMessageTone('success')
      setMessage(t('product.systems.secretRevoked', { name: item.display_name, purpose }))
      if (onChanged) {
        try { await onChanged() }
        catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) }
      }
    } catch (cause) {
      const reason = systemMutationError(cause)
      setMessageTone('error')
      setMessage(t('product.systems.secretRevokeFailed', { purpose, reason }))
      if (cause instanceof ApiRequestError && cause.status === 409) await refresh()
    } finally {
      setRevokingSecret('')
    }
  }
  return <>
    <PageHeader title={t('product.systems.title')} />
    <div className="system-setup">
      <Surface tone="inset">
        <header><span><ServerCog size={18} />{t('product.systems.add')}</span></header>
        <div className="authoring-grid">
          <label><span>{t('product.systems.type')}</span><select value={selected} onChange={(event) => selectProfile(event.target.value)} disabled={systemFormBusy}>{visibleProfiles.map((item) => { const key = `${item.profile_id}@${item.profile_version}`; return <option value={key} key={key}>{item.display_name} · {item.profile_version}{latestProfileKeys.has(key) ? '' : ` · ${t('product.systems.legacyProfile')}`}</option> })}</select></label>
          <label><span>{t('product.systems.name')}</span><input value={displayName} disabled={systemFormBusy} onChange={(event) => setDisplayName(event.target.value)} /></label>
          {profile?.direct_service_supported && <label><span>{t('product.systems.connectionMode')}</span><select value={connectionMode} disabled={systemFormBusy} onChange={(event) => { const value = event.target.value as 'managed_worker' | 'direct_service'; setConnectionMode(value); if (value === 'direct_service') setProvider('local') }}><option value="managed_worker">{t('product.systems.managedWorkerMode')}</option><option value="direct_service">{t('product.systems.directServiceMode')}</option></select></label>}
          <label><span>{t('product.systems.execution')}</span><select value={provider} disabled={systemFormBusy || connectionMode === 'direct_service'} onChange={(event) => setProvider(event.target.value as 'local' | 'docker')}><option value="local">{t('product.systems.local')}</option><option value="docker" disabled={!profile?.docker_available}>{t('product.systems.docker')}</option></select></label>
          {profile?.direct_service_supported && connectionMode === 'direct_service' && <label><span>{t('product.systems.serviceUrl')}</span><input type="url" value={serviceUrl} disabled={systemFormBusy} onChange={(event) => setServiceUrl(event.target.value)} placeholder="http://127.0.0.1:9621" /></label>}
        </div>
        <p className="field-note">{connectionMode === 'direct_service' ? t('product.systems.directModeBoundary') : t('product.systems.managedModeBoundary')}</p>
        <p className="field-note">{t(connectionMode === 'direct_service' ? 'product.systems.directProfileScopeNote' : 'product.systems.profileScopeNote')}</p>
        <div className="authoring-actions">
          <Button onClick={() => void save()} disabled={!profile || systemFormBusy}>{saving ? t('product.systems.saving') : t('product.systems.save')}</Button>
          <Button variant="primary" onClick={() => void testDraft()} disabled={!profile || systemFormBusy}>{testingId === 'draft' ? t('product.systems.testingDraft') : t('product.systems.testDraft')}</Button>
        </div>
        <p className="field-note">{t('product.systems.draftTestNote')}</p>
        {draftTestResult && <section className="system-readiness-result" aria-live="polite"><header><div><b>{t('product.systems.draftResult')}</b><small>{t('product.systems.testedAt', { time: draftTestResult.tested_at })}</small></div><StatusBadge state={draftTestResult.status} /></header><div className="system-readiness-checks">{draftChecks.map((check) => <article key={check.id}><div><b>{check.label}</b><StatusBadge state={check.status} /></div><p>{check.message || t('product.systems.noCheckMessage')}</p></article>)}</div><code title={t('product.systems.configDigest')}>{draftTestResult.config_digest}</code></section>}
      </Surface>
      <Surface>
        <header><span>{t('product.systems.configured')}</span></header>
        <div className="resource-list resource-list--compact system-resource-list">
          {systems.map((item) => {
            const messages = item.connection_test_messages ?? {}
            const direct = item.connection_mode === 'direct_service'
            const checks = [
              { id: 'worker', label: direct ? t('product.systems.bridgeWorkerCheck') : t('product.systems.workerCheck'), status: item.worker_test_status ?? 'not_tested', message: messages.worker },
              { id: 'generation_model', label: direct ? t('product.systems.externalServiceCheck') : t('product.systems.generationModelCheck'), status: item.generation_model_test_status ?? 'not_tested', message: messages.generation_model },
              { id: 'embedding_model', label: direct ? t('product.systems.provenanceBoundaryCheck') : t('product.systems.embeddingModelCheck'), status: item.embedding_model_test_status ?? 'not_tested', message: messages.embedding_model },
            ].map((check) => {
              const key = productSystemCheckMessageKey(item.connection_mode, check.id as ProductSystemCheckId, check.status as ProductSystemCheckStatus)
              return { ...check, message: key ? t(key) : check.message }
            })
            return <article key={item.system_id}>
              <header><div><b>{item.display_name}</b><small>{item.profile_id}@{item.profile_version} · {direct ? t('product.systems.directServiceMode') : t('product.systems.managedWorkerMode')} · {item.execution_provider}</small></div><StatusBadge state={!item.profile_available ? 'unavailable' : item.readiness_current ? 'passed' : item.connection_test_status} /></header>
              {direct && <p className="field-note">{t('product.systems.savedDirectBoundary', { url: item.service_url ?? '' })}</p>}
              {!item.profile_available && <p className="system-profile-unavailable" role="status">{t('product.systems.profileUnavailable')}</p>}
              <div className="system-readiness-checks">{checks.map((check) => <article key={check.id}><div><b>{check.label}</b><StatusBadge state={check.status} /></div>{check.message && <p>{check.message}</p>}</article>)}</div>
              <SavedSystemCredentials system={item} busyKey={revokingSecret} disabled={systemFormBusy} onRevoke={(environmentKey) => void revokeSecret(item, environmentKey)} />
              <div className="system-row-actions">
                <small>{!item.profile_available ? t('product.systems.profileUnavailableAction') : item.readiness_current ? t('product.systems.readinessCurrent') : t('product.systems.readinessStale')}</small>
                <Button variant="quiet" disabled={systemFormBusy || !item.profile_available} onClick={() => void testSaved(item)}>{testingId === item.system_id ? t('product.systems.testing') : t('product.systems.testSaved')}</Button>
                <Button variant="quiet" disabled={systemFormBusy} onClick={() => void remove(item)}>{t('product.systems.delete')}</Button>
              </div>
            </article>
          })}
        </div>
      </Surface>
    </div>
    {message && <p className={messageTone === 'error' ? 'product-message product-message--error' : 'product-message'} role="status">{messageTone === 'error' ? <CircleAlert size={15} /> : <CheckCircle2 size={15} />} {message}</p>}
    {error && <ErrorBanner message={error} />}
    <DisclosureSection title={t('product.systems.credentials')}><p className="field-note">{t('product.systems.credentialsNote')}</p><div className="inline-form"><label><span>{t('product.systems.credentialKey')}</span><select value={secretKey} disabled={systemFormBusy} onChange={(event) => setSecretKey(event.target.value)}><option value="">{t('product.systems.selectCredential')}</option>{credentialOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</select></label><label><span>{t('product.systems.credentialValue')}</span><input type="password" value={secretValue} disabled={systemFormBusy} onChange={(event) => setSecretValue(event.target.value)} autoComplete="new-password" /></label></div></DisclosureSection>
  </>
}

const llmStageLabelKeys: Record<LLMStage, MessageKey> = {
  target_discovery: 'product.llm.targetDiscovery',
  question_generation: 'product.llm.questionGeneration',
  answer_evidence: 'product.llm.answerEvidence',
  review_assist: 'product.llm.reviewAssist',
  calibration: 'product.llm.calibration',
  runtime_generation: 'product.llm.runtimeGeneration',
  runtime_embedding: 'product.llm.runtimeEmbedding',
}

type LLMProviderDraft = {
  display_name: string
  kind: LLMProviderKind
  endpoint: string
  api_key: string
}

const emptyLLMProviderDraft: LLMProviderDraft = {
  display_name: '',
  kind: 'ollama',
  endpoint: 'http://127.0.0.1:11434',
  api_key: '',
}

export const llmProviderDraftHasChanges = (draft: LLMProviderDraft): boolean =>
  draft.display_name !== emptyLLMProviderDraft.display_name
  || draft.kind !== emptyLLMProviderDraft.kind
  || draft.endpoint !== emptyLLMProviderDraft.endpoint
  || draft.api_key !== emptyLLMProviderDraft.api_key

type ModelUse = 'chat' | 'embedding'

const uniqueModelNames = (values: Array<string | null | undefined>) => Array.from(new Set(values.map((value) => value?.trim() ?? '').filter(Boolean)))

const modelsForProvider = (provider: LLMProviderConfig, use: ModelUse, selected?: string | null) => {
  const typed = use === 'embedding' ? provider.available_embedding_models : provider.available_chat_models
  // Older persisted configurations do not have typed catalogues yet.  Their
  // flat catalogue is still a safe fallback until the next detection pass.
  return uniqueModelNames([...(typed ?? []), ...((typed?.length ?? 0) ? [] : provider.available_models ?? []), selected])
}

// This is a read-only view of an actual detection result.  It intentionally
// does not include a previously selected stage model, so an undetected
// provider never looks as though it has already returned a catalogue.
const detectedModelGroups = (provider: LLMProviderConfig): Array<{ label: MessageKey; models: string[] }> => {
  const fallback = uniqueModelNames(provider.available_models)
  const chatModels = uniqueModelNames(provider.available_chat_models.length ? provider.available_chat_models : fallback)
  const embeddingModels = uniqueModelNames(provider.available_embedding_models)
  if (!chatModels.length && !embeddingModels.length) return []
  const sameGroups = chatModels.length === embeddingModels.length && chatModels.every((model) => embeddingModels.includes(model))
  if (!embeddingModels.length || sameGroups) return [{ label: 'product.llm.availableModels', models: chatModels }]
  if (!chatModels.length) return [{ label: 'product.llm.embeddingModels', models: embeddingModels }]
  return [
    { label: 'product.llm.chatModels', models: chatModels },
    { label: 'product.llm.embeddingModels', models: embeddingModels },
  ]
}

export const detectedProviderModelCounts = (provider: LLMProviderConfig) => {
  const fallback = uniqueModelNames(provider.available_models)
  const chatModels = uniqueModelNames(provider.available_chat_models.length ? provider.available_chat_models : fallback)
  const embeddingModels = uniqueModelNames(provider.available_embedding_models)
  return {
    total: uniqueModelNames([...chatModels, ...embeddingModels]).length,
    chat: chatModels.length,
    embedding: embeddingModels.length,
  }
}

const bindingModelUse = (stage: LLMStage): ModelUse => stage === 'runtime_embedding' ? 'embedding' : 'chat'

const generatedProviderId = (displayName: string, providers: LLMProviderConfig[]) => {
  const stem = displayName
    .normalize('NFKD')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '') || 'model'
  let candidate = stem
  let index = 2
  const known = new Set(providers.map((provider) => provider.provider_id))
  while (known.has(candidate)) {
    candidate = `${stem}-${index}`
    index += 1
  }
  return candidate
}

export function LLMConfigurationPage() {
  const { t } = useLocale()
  const [config, setConfig] = useState<LLMConfigRevision | null>(null)
  const [providerDraft, setProviderDraft] = useState<LLMProviderDraft>(emptyLLMProviderDraft)
  const [pendingSecrets, setPendingSecrets] = useState<Record<string, string>>({})
  const [showAdd, setShowAdd] = useState(false)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [detecting, setDetecting] = useState('')
  const [measuring, setMeasuring] = useState('')
  const [dirty, setDirty] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    try {
      setConfig(await api.llmConfig())
      setDirty(false)
      setError('')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])
  useEffect(() => {
    setNavigationGuard(dirty ? t('product.llm.unsavedLeaveConfirm') : null)
    const preventUnload = (event: BeforeUnloadEvent) => { if (dirty) event.preventDefault() }
    window.addEventListener('beforeunload', preventUnload)
    return () => { window.removeEventListener('beforeunload', preventUnload); setNavigationGuard(null) }
  }, [dirty, t])
  useEffect(() => {
    if (!message) return
    const timer = window.setTimeout(() => setMessage(''), 3200)
    return () => window.clearTimeout(timer)
  }, [message])

  const providers = config?.providers ?? []
  const llmBusy = saving || detecting !== '' || measuring !== ''
  const providerMap = useMemo(() => new Map(providers.map((provider) => [provider.provider_id, provider])), [providers])
  const updateProvider = (providerId: string, patch: Partial<LLMProviderConfig>) => {
    if (llmBusy) return
    setDirty(true)
    const catalogueChanged = Object.hasOwn(patch, 'endpoint') || Object.hasOwn(patch, 'kind')
    setConfig((current) => current ? {
      ...current,
      providers: current.providers.map((provider) => provider.provider_id === providerId ? {
        ...provider,
        ...patch,
        health_status: 'not_checked',
        health_message: null,
        available_models: catalogueChanged ? [] : provider.available_models,
        available_chat_models: catalogueChanged ? [] : provider.available_chat_models,
        available_embedding_models: catalogueChanged ? [] : provider.available_embedding_models,
        last_checked_at: null,
        latency_status: catalogueChanged ? 'not_checked' : provider.latency_status,
        latency_ms: catalogueChanged ? null : provider.latency_ms,
        last_latency_checked_at: catalogueChanged ? null : provider.last_latency_checked_at,
      } : provider),
    } : current)
  }
  const updateBinding = (stage: LLMStage, patch: Partial<LLMStageBinding>) => {
    if (llmBusy) return
    setDirty(true)
    setConfig((current) => current ? { ...current, bindings: current.bindings.map((binding) => binding.stage === stage ? { ...binding, ...patch } : binding) } : current)
  }
  const openAdd = () => {
    if (llmBusy) return
    setProviderDraft(emptyLLMProviderDraft)
    setShowAdd(true)
    setError('')
  }
  const closeAdd = () => {
    if (llmProviderDraftHasChanges(providerDraft) && !window.confirm(t('product.llm.discardProviderConfirm'))) return
    setShowAdd(false)
  }
  const addProvider = () => {
    if (llmBusy) return
    if (!config || !providerDraft.display_name.trim() || !providerDraft.endpoint.trim()) {
      setError(t('product.llm.validation'))
      return
    }
    if (providerDraft.kind === 'openai_compatible' && !providerDraft.api_key.trim()) {
      setError(t('product.llm.externalKeyRequired'))
      return
    }
    const id = generatedProviderId(providerDraft.display_name, config.providers)
    const provider: LLMProviderConfig = {
      provider_id: id,
      display_name: providerDraft.display_name.trim(),
      kind: providerDraft.kind,
      endpoint: providerDraft.endpoint.trim().replace(/\/$/, ''),
      model: '',
      embedding_model: null,
      enabled: true,
      api_key_configured: false,
      health_status: 'not_checked',
      available_models: [],
      available_chat_models: [],
      available_embedding_models: [],
      health_message: null,
      last_checked_at: null,
      latency_status: 'not_checked',
      latency_ms: null,
      last_latency_checked_at: null,
    }
    setConfig({ ...config, providers: [...config.providers, provider] })
    setDirty(true)
    if (providerDraft.api_key) setPendingSecrets((current) => ({ ...current, [id]: providerDraft.api_key }))
    setShowAdd(false)
  }
  const save = async (): Promise<boolean> => {
    if (!config || llmBusy) return false
    if (!dirty) return true
    const missingKey = config.providers.find((provider) => provider.kind === 'openai_compatible' && !provider.api_key_configured && !pendingSecrets[provider.provider_id]?.trim())
    if (missingKey) {
      setError(t('product.llm.externalKeyRequired'))
      return false
    }
    setSaving(true)
    setError('')
    try {
      const saved = await api.saveLlmConfig({
        base_revision_id: config.revision_id,
        providers: config.providers.map(({ provider_id, display_name, kind, endpoint, model, embedding_model, enabled }) => ({ provider_id, display_name, kind, endpoint, model, embedding_model, enabled })),
        bindings: config.bindings,
        actor: 'local-user',
        reason: 'edited in model settings',
        secrets: pendingSecrets,
      })
      setConfig(saved)
      setPendingSecrets({})
      setDirty(false)
      setMessage(t('product.llm.saved'))
      return true
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
      return false
    } finally {
      setSaving(false)
    }
  }
  const detectProviderModels = async (providerId: string) => {
    if (llmBusy) return
    setDetecting(providerId)
    setMessage('')
    setError('')
    try {
      // An edited endpoint/model must be saved before it can be checked.  A
      // clean check only updates the operational health observation and does
      // not create a needless configuration revision.
      if (dirty && !(await save())) return
      const tested = await api.testLlmProvider(providerId)
      setConfig((current) => current ? { ...current, providers: current.providers.map((provider) => provider.provider_id === providerId ? tested : provider) } : current)
      const counts = detectedProviderModelCounts(tested)
      setMessage(t('product.llm.modelsDetected', {
        count: counts.total,
        chatCount: counts.chat,
        embeddingCount: counts.embedding,
        status: t(`status.${tested.health_status}` as MessageKey),
      }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setDetecting('')
    }
  }
  const measureProviderLatency = async (providerId: string) => {
    if (llmBusy) return
    setMeasuring(providerId)
    setMessage('')
    setError('')
    try {
      // A changed service address needs saving before this operational probe
      // can run against the same provider configuration the user sees.
      if (dirty && !(await save())) return
      const measured = await api.measureLlmProviderLatency(providerId)
      setConfig((current) => current ? { ...current, providers: current.providers.map((provider) => provider.provider_id === providerId ? measured : provider) } : current)
      if (measured.latency_status === 'measured' && measured.latency_ms !== null) {
        setMessage(t('product.llm.latencyMeasured', { latency: measured.latency_ms }))
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setMeasuring('')
    }
  }

  if (loading) return <div className="llm-page"><div className="formal-loading"><span className="loading__bar" /><p>{t('common.checking')}</p></div></div>
  if (!config) return <div className="llm-page">{error && <ErrorBanner message={error} />}</div>

  return <>
    <PageHeader title={t('product.llm.title')} actions={<Button variant="primary" onClick={() => void save()} disabled={!dirty || llmBusy}><CheckCircle2 size={15} />{saving ? t('product.llm.saving') : t('product.llm.save')}</Button>} />
    <div className="llm-page">
      <section className="llm-section">
        <header className="llm-section__header"><div><h2>{t('product.llm.providers')}</h2></div><Button onClick={openAdd} disabled={llmBusy}><Plus size={15} />{t('product.llm.addProvider')}</Button></header>
        <div className="llm-provider-list">{providers.map((provider) => <article className="llm-provider-card" key={provider.provider_id}>
          <header className="llm-provider-card__header"><div className="llm-provider-card__identity"><span className="llm-provider-card__icon"><BrainCircuit size={16} /></span><div><b>{provider.display_name}</b><small>{provider.kind === 'ollama' ? t('product.llm.ollama') : t('product.llm.openaiCompatible')}</small></div></div><StatusBadge state={provider.health_status} /></header>
          <div className="llm-provider-grid">
            <label className="llm-provider-grid__wide"><span>{t('product.llm.endpoint')}</span><input value={provider.endpoint} disabled={llmBusy} onChange={(event) => updateProvider(provider.provider_id, { endpoint: event.target.value })} /></label>
            <label className="llm-provider-enabled"><input type="checkbox" checked={provider.enabled} disabled={llmBusy} onChange={(event) => updateProvider(provider.provider_id, { enabled: event.target.checked })} />{t('product.llm.providerEnabled')}</label>
            {provider.kind === 'openai_compatible' && <label className="llm-provider-grid__wide"><span>{t('product.llm.apiKeyRequired')}</span><input required type="password" autoComplete="new-password" value={pendingSecrets[provider.provider_id] ?? ''} disabled={llmBusy} placeholder={provider.api_key_configured ? t('product.llm.apiKeyConfigured') : t('product.llm.apiKeyEmpty')} onChange={(event) => { if (llmBusy) return; setPendingSecrets((current) => ({ ...current, [provider.provider_id]: event.target.value })); setDirty(true) }} /></label>}
            <div className="llm-provider-grid__wide llm-provider-grid__actions"><Button variant="quiet" onClick={() => void measureProviderLatency(provider.provider_id)} disabled={detecting !== '' || measuring !== '' || saving}>{measuring === provider.provider_id ? <><Gauge size={13} className="spin" />{t('product.llm.measuring')}</> : <><Gauge size={13} />{t('product.llm.measureLatency')}</>}</Button><Button variant="quiet" onClick={() => void detectProviderModels(provider.provider_id)} disabled={detecting !== '' || measuring !== '' || saving}>{detecting === provider.provider_id ? <><RefreshCw size={13} className="spin" />{t('product.llm.testing')}</> : <><RefreshCw size={13} />{t('product.llm.detectModels')}</>}</Button>{provider.latency_status === 'measured' && provider.latency_ms !== null && <span className="llm-latency" title={t('product.llm.latency')}><Gauge size={12} />{provider.latency_ms} ms</span>}{(provider.latency_status === 'unreachable' || provider.latency_status === 'invalid') && <span className="llm-latency llm-latency--failed">{t('product.llm.speedUnavailable')}</span>}</div>
            {detectedModelGroups(provider).length > 0 && <div className="llm-provider-grid__wide llm-provider-catalog">{detectedModelGroups(provider).map((group) => <div className="llm-provider-catalog__group" key={group.label}><span>{t(group.label)}</span><div>{group.models.map((model) => <code key={model}>{model}</code>)}</div></div>)}</div>}
          </div>
        </article>)}</div>
      </section>
      <section className="llm-section">
        <header className="llm-section__header"><div><h2>{t('product.llm.modelConfiguration')}</h2><p className="field-note">{t('product.llm.runtimeSelectedInEvaluation')}</p></div></header>
        <div className="llm-stage-list"><div className="llm-stage-list__head"><span>{t('product.llm.scenario')}</span><span>{t('product.llm.modelProvider')}</span><span>{t('product.llm.selectedModel')}</span></div>{config.bindings.filter((binding) => binding.stage !== 'runtime_generation' && binding.stage !== 'runtime_embedding').map((binding) => {
          const provider = providerMap.get(binding.provider_id)
          const modelUse = bindingModelUse(binding.stage)
          const options = provider ? modelsForProvider(provider, modelUse, binding.model) : []
          return <div className="llm-stage-row" key={binding.stage}><div className="llm-stage-row__name"><b>{t(llmStageLabelKeys[binding.stage])}</b><label className="llm-stage-enabled"><input type="checkbox" checked={binding.enabled} disabled={llmBusy} onChange={(event) => updateBinding(binding.stage, { enabled: event.target.checked })} />{t('product.llm.stageEnabled')}</label></div><select value={binding.provider_id} disabled={llmBusy || !binding.enabled} onChange={(event) => { const nextProvider = providerMap.get(event.target.value); const use = bindingModelUse(binding.stage); const choices = nextProvider ? modelsForProvider(nextProvider, use, use === 'embedding' ? nextProvider.embedding_model : nextProvider.model) : []; updateBinding(binding.stage, { provider_id: event.target.value, model: choices[0] ?? null }) }}>{providers.map((item) => { const itemOptions = modelsForProvider(item, modelUse, modelUse === 'embedding' ? item.embedding_model : item.model); return <option disabled={!itemOptions.length} key={item.provider_id} value={item.provider_id}>{item.display_name}</option> })}</select><select value={binding.model ?? ''} disabled={llmBusy || !binding.enabled || !options.length} onChange={(event) => updateBinding(binding.stage, { model: event.target.value || null })}>{options.length ? options.map((model) => <option value={model} key={model}>{model}</option>) : <option value="">{t('product.llm.detectFirst')}</option>}</select></div>
        } )}</div>
      </section>
      {message && <p className="product-message"><CheckCircle2 size={15} />{message}</p>}
      {error && <ErrorBanner message={error} />}
    </div>
    {showAdd && <Modal title={t('product.llm.addTitle')} closeLabel={t('product.llm.cancel')} onClose={closeAdd} className="llm-provider-modal"><div className="llm-provider-form"><label><span>{t('product.llm.providerName')}</span><input value={providerDraft.display_name} onChange={(event) => setProviderDraft((current) => ({ ...current, display_name: event.target.value }))} /></label><label><span>{t('product.llm.providerType')}</span><select value={providerDraft.kind} onChange={(event) => setProviderDraft((current) => ({ ...current, kind: event.target.value as LLMProviderKind, api_key: event.target.value === 'ollama' ? '' : current.api_key }))}><option value="ollama">{t('product.llm.ollama')}</option><option value="openai_compatible">{t('product.llm.openaiCompatible')}</option></select></label><label className="llm-provider-form__wide"><span>{t('product.llm.endpoint')}</span><input value={providerDraft.endpoint} onChange={(event) => setProviderDraft((current) => ({ ...current, endpoint: event.target.value }))} /></label>{providerDraft.kind === 'openai_compatible' && <label className="llm-provider-form__wide"><span>{t('product.llm.apiKeyRequired')}</span><input required type="password" autoComplete="new-password" value={providerDraft.api_key} onChange={(event) => setProviderDraft((current) => ({ ...current, api_key: event.target.value }))} /></label>}<div className="llm-provider-form__actions"><Button onClick={closeAdd}>{t('product.llm.cancel')}</Button><Button variant="primary" onClick={addProvider}>{t('product.llm.add')}</Button></div></div></Modal>}
  </>
}

const finalizedEvaluationDraftStorageKey = 'rag-eval-webui.finalized-evaluation-drafts'

function finalizedEvaluationDraftIds(): Set<string> {
  try {
    const value = JSON.parse(window.localStorage.getItem(finalizedEvaluationDraftStorageKey) ?? '[]')
    return new Set(Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [])
  } catch {
    return new Set()
  }
}

function rememberFinalizedEvaluationDraft(draftId: string): void {
  try {
    const values = [draftId, ...finalizedEvaluationDraftIds()].slice(0, 100)
    window.localStorage.setItem(finalizedEvaluationDraftStorageKey, JSON.stringify(values))
  } catch {
    // A storage hint must never prevent a server-confirmed evaluation run.
  }
}

export function NewEvaluationPage({ formalDatasets, onQueued }: { formalDatasets: FormalDatasetsResponse; onQueued: () => void }) {
  const { t } = useLocale()
  const [profiles, setProfiles] = useState<SystemProfile[]>([])
  const [systems, setSystems] = useState<ProductSystemSummary[]>([])
  const [modelChoices, setModelChoices] = useState<EvaluationModelChoice[]>([])
  const [embeddingChoices, setEmbeddingChoices] = useState<EvaluationModelChoice[]>([])
  const [datasetValue, setDatasetValue] = useState('')
  const [runName, setRunName] = useState('')
  const [systemId, setSystemId] = useState('')
  const [model, setModel] = useState('')
  const [embedding, setEmbedding] = useState('')
  const [queryMode, setQueryMode] = useState('')
  const [mode, setMode] = useState<'basic' | 'advanced'>('basic')
  const [candidateK, setCandidateK] = useState('')
  const [contextK, setContextK] = useState('')
  const [tokenBudget, setTokenBudget] = useState('')
  const [queryTimeoutSeconds, setQueryTimeoutSeconds] = useState('300')
  const [generateAnswer, setGenerateAnswer] = useState('default')
  const [seed, setSeed] = useState('0')
  const [repetitions, setRepetitions] = useState('1')
  const [draft, setDraft] = useState<EvaluationDraft | null>(null)
  const [preview, setPreview] = useState<ExperimentSpec | null>(null)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [previewBusy, setPreviewBusy] = useState(false)
  const [runBusy, setRunBusy] = useState(false)
  const previewRequest = useRef(0)

  useEffect(() => {
    let cancelled = false
    void Promise.all([api.profiles(), api.productSystems(), api.llmConfig(), api.evaluationDrafts()]).then(([nextProfiles, nextSystems, llmConfig, savedDrafts]) => {
      if (cancelled) return
      const nextModels = evaluationModelChoices(llmConfig.providers, 'chat')
      const nextEmbeddings = evaluationModelChoices(llmConfig.providers, 'embedding')
      setProfiles(nextProfiles)
      setSystems(nextSystems)
      setModelChoices(nextModels)
      setEmbeddingChoices(nextEmbeddings)
      const finalizedIds = finalizedEvaluationDraftIds()
      const restorableCandidates = [...savedDrafts]
        .filter((item) => !item.draft_id || !finalizedIds.has(item.draft_id))
        .sort((left, right) => (right.updated_at ?? right.created_at ?? '').localeCompare(left.updated_at ?? left.created_at ?? ''))
      const restorableDraft = restorableCandidates
        .find((item) => isEvaluationDraftRestorable(item, formalDatasets.releases, nextSystems, nextModels, nextEmbeddings))
      if (restorableDraft) {
        const adapter = restorableDraft.adapter_overrides
        const query = restorableDraft.query_overrides
        const numericValue = (value: unknown, fallback = '') => typeof value === 'number' && Number.isFinite(value) ? String(value) : fallback
        setDatasetValue(`release:${restorableDraft.dataset_release_id}`)
        setRunName(restorableDraft.display_name)
        setSystemId(restorableDraft.system_id)
        if (restorableDraft.runtime_model_selection) {
          const generation = restorableDraft.runtime_model_selection.generation
          const embeddingSelection = restorableDraft.runtime_model_selection.embedding
          setModel(`${generation.provider_id}\u001f${generation.model}`)
          setEmbedding(`${embeddingSelection.provider_id}\u001f${embeddingSelection.model}`)
        } else {
          setModel('')
          setEmbedding('')
        }
        setQueryMode(typeof adapter.query_mode === 'string' ? adapter.query_mode : '')
        setMode(restorableDraft.mode)
        setCandidateK(numericValue(adapter.retrieval_candidate_k))
        setContextK(numericValue(adapter.final_context_k))
        setTokenBudget(numericValue(adapter.max_context_tokens))
        setQueryTimeoutSeconds(numericValue(adapter.query_timeout_seconds, '300'))
        setGenerateAnswer(typeof query.generate_answer === 'boolean' ? (query.generate_answer ? 'on' : 'off') : 'default')
        setSeed(String(restorableDraft.seed))
        setRepetitions(String(restorableDraft.repetitions))
        setDraft(restorableDraft)
        setMessage(t('product.wizard.draftRestored'))
      } else {
        const firstReadySystem = nextSystems.find((item) => item.readiness_current)
        if (firstReadySystem) setSystemId(firstReadySystem.system_id)
        setModel(nextModels[0]?.value ?? '')
        setEmbedding(nextEmbeddings[0]?.value ?? '')
        if (restorableCandidates.length) setMessage(t('product.wizard.draftUnavailable'))
      }
    }).catch((cause) => setError(cause instanceof Error ? cause.message : String(cause)))
    return () => { cancelled = true }
  }, [])

  const selectedReleaseId = datasetValue.startsWith('release:') ? datasetValue.slice('release:'.length) : null
  const selectedRelease = formalDatasets.releases.find((item) => item.release_id === selectedReleaseId)
  const system = systems.find((item) => item.system_id === systemId && item.readiness_current)
  const profile = profiles.find((item) => item.profile_id === system?.profile_id && item.profile_version === system?.profile_version)
  const queryModes = profile?.query_modes ?? []
  const queryTimeoutMinimum = profile?.query_timeout_min_seconds ?? null
  const validDataset = Boolean(selectedRelease?.runnable)
  const selectedModel = modelChoices.find((item) => item.value === model)
  const selectedEmbedding = embeddingChoices.find((item) => item.value === embedding)
  const directServiceMode = system?.connection_mode === 'direct_service'

  const clearPreview = () => {
    if (previewBusy || runBusy) return
    previewRequest.current += 1
    setPreview(null)
    setMessage('')
    setError('')
  }
  const buildDraft = (): EvaluationDraftRequest | null => {
    if (!validDataset || !system || !profile) return null
    if (!directServiceMode && (!selectedModel || !selectedEmbedding)) throw new Error(t('product.wizard.modelsRequired'))
    const parseInteger = (value: string, minimum: number, label: string): number | undefined => {
      if (!value.trim()) return undefined
      const parsed = Number(value)
      if (!Number.isInteger(parsed) || parsed < minimum) throw new Error(t('product.wizard.invalidInteger', { label, minimum }))
      return parsed
    }
    const candidate = mode === 'advanced' ? parseInteger(candidateK, 1, t('product.wizard.candidateK')) : undefined
    const context = mode === 'advanced' ? parseInteger(contextK, 1, t('product.wizard.contextK')) : undefined
    const tokens = mode === 'advanced' ? parseInteger(tokenBudget, 1, t('product.wizard.tokenBudget')) : undefined
    // Timeout support and its lower bound are declared by the selected
    // immutable profile; the WebUI never branches on a concrete RAG name.
    const queryTimeout = queryTimeoutMinimum !== null
      ? parseInteger(queryTimeoutSeconds || '0', queryTimeoutMinimum, t('product.wizard.queryTimeout'))
      : undefined
    const selectedSeed = mode === 'advanced' ? parseInteger(seed, 0, t('product.wizard.seed')) ?? 0 : 0
    const selectedRepetitions = mode === 'advanced' ? parseInteger(repetitions, 1, t('product.wizard.repetitions')) ?? 1 : 1
    const retrieval = {
      ...(candidate === undefined ? {} : { retrieval_candidate_k: candidate }),
      ...(context === undefined ? {} : { final_context_k: context }),
      ...(tokens === undefined ? {} : { max_context_tokens: tokens }),
    }
    const queryOverrides: Record<string, unknown> = {
      ...retrieval,
      ...(mode === 'advanced' && generateAnswer !== 'default' ? { generate_answer: generateAnswer === 'on' } : {}),
    }
    return {
      ...(draft?.draft_id ? { draft_id: draft.draft_id } : {}),
      mode,
      dataset_release_id: selectedRelease!.release_id,
      system_id: system.system_id,
      profile_id: profile.profile_id,
      profile_version: profile.profile_version,
      // Empty intentionally delegates to the API's frozen, readable default
      // (system + creation time + short Run ID).  A person can provide an
      // explicit title without it becoming a scoring/configuration setting.
      display_name: runName.trim(),
      ...(directServiceMode ? {} : {
        generation_provider_id: selectedModel!.provider_id,
        generation_model: selectedModel!.model,
        embedding_provider_id: selectedEmbedding!.provider_id,
        embedding_model: selectedEmbedding!.model,
      }),
      adapter_overrides: {
        ...(queryMode ? { query_mode: queryMode } : {}),
        ...retrieval,
        ...(queryTimeout === undefined ? {} : { query_timeout_seconds: queryTimeout }),
      },
      query_overrides: queryOverrides,
      metric_overrides: {},
      case_ids: null,
      seed: selectedSeed,
      repetitions: selectedRepetitions,
    }
  }
  const previewSpec = async () => {
    if (previewBusy || runBusy) return
    const request = ++previewRequest.current
    setPreviewBusy(true)
    setMessage('')
    setError('')
    try {
      const value = buildDraft()
      if (!value) return
      let saved: EvaluationDraft
      try {
        saved = await api.saveEvaluationDraft(value)
      } catch (cause) {
        const detail = cause instanceof Error ? cause.message : String(cause)
        if (!value.draft_id || !detail.includes('already finalized')) throw cause
        saved = await api.saveEvaluationDraft({ ...value, draft_id: undefined })
      }
      if (request !== previewRequest.current) return
      setDraft(saved)
      const result = await api.previewEvaluationDraft(saved.draft_id || '')
      if (request !== previewRequest.current) return
      setPreview(result)
      setMessage(t('product.wizard.ready'))
      setError('')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
      setPreview(null)
    } finally {
      if (request === previewRequest.current) setPreviewBusy(false)
    }
  }
  const run = async () => {
    if (!draft?.draft_id || runBusy || previewBusy) return
    const usesRemoteModel = !directServiceMode && (selectedModel?.provider_kind === 'openai_compatible' || selectedEmbedding?.provider_kind === 'openai_compatible')
    if (usesRemoteModel && !window.confirm(t('product.wizard.remoteRunConfirm'))) return
    setRunBusy(true)
    try {
      await api.finalizeEvaluationDraft(draft.draft_id)
      rememberFinalizedEvaluationDraft(draft.draft_id)
      setMessage(t('product.wizard.queued'))
      setError('')
      onQueued()
    } catch (cause) { setError(cause instanceof Error ? cause.message : String(cause)) } finally { setRunBusy(false) }
  }

  return <>
    <PageHeader title={t('product.wizard.title')} />
    <ol className="wizard-steps"><li className={validDataset ? 'done' : ''}>{t('product.wizard.stepDataset')}</li><li className={system ? 'done' : ''}>{t('product.wizard.stepSystem')}</li><li className={preview ? 'done' : ''}>{t('product.wizard.stepReview')}</li><li>{t('product.wizard.stepRun')}</li></ol>
    <Surface className="wizard-form">
      <fieldset className="wizard-form__fieldset" disabled={previewBusy || runBusy} aria-busy={previewBusy || runBusy}>
      <div className="authoring-actions"><span className="field-note">{t('product.wizard.mode')}</span><SegmentedControl label={t('product.wizard.mode')} value={mode} onChange={(value) => { setMode(value); clearPreview() }} options={[{ value: 'basic', label: t('product.wizard.basicMode') }, { value: 'advanced', label: t('product.wizard.advancedMode') }]} /></div>
      <div className="authoring-grid">
        <label><span>{t('product.wizard.runName')}</span><input value={runName} maxLength={160} placeholder={t('product.wizard.runNamePlaceholder')} onChange={(event) => { setRunName(event.target.value); clearPreview() }} /><small className="field-note">{t('product.wizard.runNameHint')}</small></label>
        <label><span>{t('product.wizard.dataset')}</span><select value={datasetValue} onChange={(event) => { setDatasetValue(event.target.value); clearPreview() }}><option value="">{t('product.wizard.selectDataset')}</option>{formalDatasets.releases.map((item) => <option value={`release:${item.release_id}`} disabled={!item.runnable} key={item.release_id}>{item.name}{item.name === item.version ? '' : ` · ${item.version}`} · {t('product.datasets.caseCount', { count: item.case_count })}{item.runnable ? '' : ` · ${t('product.wizard.datasetUnavailable')}`}</option>)}</select>{selectedRelease && !selectedRelease.runnable && <small className="field-note">{t('product.wizard.datasetUnavailableReason', { reason: selectedRelease.runtime_reason || t('product.wizard.datasetUnavailable') })}</small>}{selectedRelease?.runnable && <small className="field-note">{t('product.wizard.formalDatasetNote')}</small>}</label>
        <label><span>{t('product.wizard.system')}</span><select value={systemId} onChange={(event) => { setSystemId(event.target.value); setQueryMode(''); clearPreview() }}><option value="">{t('product.wizard.selectSystem')}</option>{systems.map((item) => { const unavailableKey = productSystemUnavailabilityMessageKey(item); return <option value={item.system_id} key={item.system_id} disabled={unavailableKey !== null}>{item.display_name}{unavailableKey ? ` · ${t(unavailableKey)}` : ''}</option> })}</select></label>
        <label><span>{t('product.wizard.model')}</span><select value={directServiceMode ? 'service-owned' : model} onChange={(event) => { setModel(event.target.value); clearPreview() }} disabled={directServiceMode || !modelChoices.length}>{directServiceMode ? <option value="service-owned">{t('product.wizard.serviceManagedUnverified')}</option> : <><option value="">{modelChoices.length ? t('product.wizard.selectModel') : t('product.wizard.detectModelsFirst')}</option>{modelChoices.map((item) => <option value={item.value} key={item.value}>{item.label}</option>)}</>}</select><small className="field-note">{directServiceMode ? t('product.wizard.directModelBoundary') : t('product.wizard.modelSource')}</small></label>
        <label><span>{t('product.wizard.embedding')}</span><select value={directServiceMode ? 'service-owned' : embedding} onChange={(event) => { setEmbedding(event.target.value); clearPreview() }} disabled={directServiceMode || !embeddingChoices.length}>{directServiceMode ? <option value="service-owned">{t('product.wizard.serviceManagedUnverified')}</option> : <><option value="">{embeddingChoices.length ? t('product.wizard.selectEmbedding') : t('product.wizard.detectModelsFirst')}</option>{embeddingChoices.map((item) => <option value={item.value} key={item.value}>{item.label}</option>)}</>}</select><small className="field-note">{directServiceMode ? t('product.wizard.directEmbeddingBoundary') : t('product.wizard.embeddingSource')}</small></label>
        <label><span>{t('product.wizard.queryMode')}</span><select value={queryMode} onChange={(event) => { setQueryMode(event.target.value); clearPreview() }}><option value="">{t('product.wizard.queryModeDefault')}</option>{queryModes.map((item) => <option value={item} key={item}>{t(`product.wizard.queryMode.${item}` as MessageKey)}</option>)}</select><small className="field-note">{t('product.wizard.queryModeHelp')}</small></label>
      </div>
      {mode === 'advanced' && <DisclosureSection title={t('product.wizard.advancedConfig')} open><p className="field-note">{t('product.wizard.advancedHelp')}</p><div className="authoring-grid">
        <label><span>{t('product.wizard.candidateK')}</span><select value={candidateK} onChange={(event) => { setCandidateK(event.target.value); clearPreview() }}><option value="">{t('product.wizard.useSystemDefault')}</option>{[10, 20, 40, 80].map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
        <label><span>{t('product.wizard.contextK')}</span><select value={contextK} onChange={(event) => { setContextK(event.target.value); clearPreview() }}><option value="">{t('product.wizard.useSystemDefault')}</option>{[1, 3, 5, 8, 10].map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
        <label><span>{t('product.wizard.tokenBudget')}</span><select value={tokenBudget} onChange={(event) => { setTokenBudget(event.target.value); clearPreview() }}><option value="">{t('product.wizard.useSystemDefault')}</option>{[2048, 4096, 8192, 12000, 16384].map((value) => <option value={value} key={value}>{value.toLocaleString()}</option>)}</select></label>
        <label><span>{t('product.wizard.metricRange')}</span><select value="native-v2" disabled><option value="native-v2">{t('product.wizard.metricBalanced')}</option></select></label>
        {queryTimeoutMinimum !== null && <label><span>{t('product.wizard.queryTimeout')}</span><input type="number" min={queryTimeoutMinimum} step={queryTimeoutMinimum} inputMode="numeric" value={queryTimeoutSeconds} onChange={(event) => { setQueryTimeoutSeconds(event.target.value); clearPreview() }} /><small className="field-note">{t('product.wizard.queryTimeoutHelp')}</small></label>}
        <label><span>{t('product.wizard.answerGeneration')}</span><select value={generateAnswer} onChange={(event) => { setGenerateAnswer(event.target.value); clearPreview() }}><option value="default">{t('product.wizard.useSystemDefault')}</option><option value="on">{t('product.wizard.answerGenerationOn')}</option><option value="off">{t('product.wizard.answerGenerationOff')}</option></select></label>
        <label><span>{t('product.wizard.repetitions')}</span><select value={repetitions} onChange={(event) => { setRepetitions(event.target.value); clearPreview() }}>{[1, 3, 5, 10].map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
        <label><span>{t('product.wizard.seed')}</span><input inputMode="numeric" value={seed} onChange={(event) => { setSeed(event.target.value); clearPreview() }} /><small className="field-note">{t('product.wizard.seedHelp')}</small></label>
      </div></DisclosureSection>}
      {directServiceMode && <p className="field-note">{t('product.wizard.directProvenanceBoundary')}</p>}
      <div className="authoring-actions"><Button onClick={() => void previewSpec()} disabled={previewBusy || runBusy || !validDataset || !system || (!directServiceMode && (!selectedModel || !selectedEmbedding))}>{previewBusy ? t('product.wizard.preparingPreview') : t('product.wizard.review')}</Button><Button variant="primary" onClick={() => void run()} disabled={runBusy || previewBusy || !preview}>{runBusy ? t('product.wizard.queueing') : t('product.wizard.run')} {!runBusy && <Play size={16} />}</Button></div>
      {(previewBusy || runBusy || preview) && <section className="evaluation-frozen-summary" role="status"><ShieldCheck size={17} /><div><b>{t('product.wizard.frozenSummaryTitle')}</b><small>{selectedRelease?.name ?? t('common.none')} · {system?.display_name ?? t('common.none')} · {directServiceMode ? t('product.wizard.serviceManagedUnverified') : `${selectedModel?.label ?? t('common.none')} · ${selectedEmbedding?.label ?? t('common.none')}`}</small></div></section>}
      </fieldset>
    </Surface>
    {message && <p className="product-message"><CheckCircle2 size={15} /> {message}</p>}
    {error && <ErrorBanner message={error} />}
    {preview && <DisclosureSection title={t('product.wizard.canonicalSpec')}><pre className="canonical-spec">{JSON.stringify(preview, null, 2)}</pre></DisclosureSection>}
  </>
}
