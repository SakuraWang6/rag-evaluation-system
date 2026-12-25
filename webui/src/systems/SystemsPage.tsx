import { useEffect, useState } from 'react'
import { CheckCircle2, CircleAlert, ServerCog, Trash2 } from 'lucide-react'
import { api, ApiRequestError } from '../api'
import { PageHeader } from '../components/AppShell'
import { Empty, ErrorBanner } from '../components/feedback'
import { Button, DisclosureSection, StatusBadge, Surface } from '../components/primitives'
import type { MessageKey } from '../i18n'
import { useLocale } from '../i18n/context'
import { setNavigationGuard } from '../navigationGuard'
import type { ProductSystemDraftTestResult, ProductSystemSummary, SystemConnectionPayload, SystemProfile } from '../types'
import {
  configuredProfile,
  connectionCredentialKeys,
  connectionKey,
  newConnectionAllowed,
  defaultSystemProfileKey,
  productSystemCheckMessageKey,
  productSystemCredentialPurpose,
  profileKey,
  runtimeModelOwner,
  visibleSystemProfiles,
  type ModelOwner,
  type ProductSystemCheckId,
  type ProductSystemCheckStatus,
} from './profiles'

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
  system: Pick<ProductSystemSummary, 'system_id' | 'connection_id' | 'display_name' | 'secret_keys'>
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
        const operationKey = productSystemSecretOperationKey(connectionKey(system), environmentKey)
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

export function SystemProfilePicker({ profiles, value, disabled, onChange }: {
  profiles: SystemProfile[]
  value: string
  disabled: boolean
  onChange: (value: string) => void
}) {
  const { t } = useLocale()
  return <label>
    <span>{t('product.systems.type')}</span>
    <select value={value} onChange={(event) => onChange(event.target.value)} disabled={disabled || !profiles.length}>
      <option value="">{t('product.systems.selectProfile')}</option>
      {profiles.map((item) => (
        <option value={profileKey(item)} key={profileKey(item)}>
          {item.display_name} · {item.profile_version}{item.is_latest ? '' : ` · ${t('product.systems.legacyProfile')}`}
        </option>
      ))}
    </select>
  </label>
}

function testConfirmation(owner: ModelOwner | null): MessageKey {
  if (owner === 'worker') return 'product.systems.workerTestInvocationConfirm'
  if (owner === 'service') return 'product.systems.directTestInvocationConfirm'
  return 'product.systems.testInvocationConfirm'
}

type ReadinessCheck = { status: ProductSystemCheckStatus, message?: string | null }

export function ReadinessChecks({ owner, worker, model, embedding }: {
  owner: ModelOwner | null
  worker: ReadinessCheck
  model: ReadinessCheck
  embedding: ReadinessCheck
}) {
  const { t } = useLocale()
  const direct = owner === 'service'
  const checks: Array<ReadinessCheck & { id: ProductSystemCheckId, label: MessageKey }> = [
    { id: 'worker', label: direct ? 'product.systems.bridgeWorkerCheck' : 'product.systems.workerCheck', ...worker },
  ]
  // All responses share the same shape. Only display checks actually performed.
  if (owner && owner !== 'worker') checks.push(
    { id: 'generation_model', label: direct ? 'product.systems.externalServiceCheck' : 'product.systems.generationModelCheck', ...model },
    { id: 'embedding_model', label: direct ? 'product.systems.provenanceBoundaryCheck' : 'product.systems.embeddingModelCheck', ...embedding },
  )
  return <div className="system-readiness-checks">{checks.map((check) => {
    const key = productSystemCheckMessageKey(direct ? 'direct_service' : 'managed_worker', check.id, check.status)
    const message = key ? t(key) : check.message
    return <article key={check.id}>
      <div><b>{t(check.label)}</b><StatusBadge state={check.status} /></div>
      {message && <p>{message}</p>}
    </article>
  })}</div>
}

export function ProductSystemsPage({ onChanged }: { onChanged?: () => Promise<void> }) {
  const { t } = useLocale()
  const [profiles, setProfiles] = useState<SystemProfile[]>([])
  const [systems, setSystems] = useState<ProductSystemSummary[]>([])
  const [selected, setSelected] = useState('')
  const [binding, setBinding] = useState('')
  const [newId, setNewId] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [provider, setProvider] = useState<'local' | 'docker'>('local')
  const [connectionMode, setConnectionMode] = useState<'managed_worker' | 'direct_service'>('managed_worker')
  const [serviceUrl, setServiceUrl] = useState('')
  const [loaded, setLoaded] = useState(false)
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
  const refresh = async () => {
    try {
      const [nextProfiles, nextSystems] = await Promise.all([api.profiles(), api.productSystems()])
      const visible = visibleSystemProfiles(nextProfiles, nextSystems)
      setProfiles(visible)
      setSystems(nextSystems)
      setSelected((current) => visible.some((profile) => profileKey(profile) === current)
        ? current
        : defaultSystemProfileKey(visible, nextSystems))
      setLoaded(true)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    }
  }
  useEffect(() => { void refresh() }, [])
  const profile = profiles.find((item) => profileKey(item) === selected)
  const creating = binding === ':new'
  const choices = systems.filter(item => item.system_id === profile?.system_id)
  const savedSystem = choices.find(item => (item.connection_id ?? '') === binding)
  const connectionId = creating ? newId.trim() : binding
  const configured = savedSystem && profileKey(savedSystem) === selected ? savedSystem : undefined
  const baselineDisplayName = configured?.display_name ?? profile?.display_name ?? ''
  const baselineProvider = configured?.execution_provider ?? 'local'
  const baselineConnectionMode = configured?.connection_mode ?? 'managed_worker'
  const baselineServiceUrl = configured?.service_url ?? ''
  const systemDraftDirty = Boolean(
    newId || secretKey || secretValue ||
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
  useEffect(() => {
    setDisplayName(baselineDisplayName)
    setProvider(baselineProvider)
    setConnectionMode(baselineConnectionMode)
    setServiceUrl(baselineServiceUrl)
    setSecretKey('')
    setSecretValue('')
  }, [selected, binding, baselineDisplayName, baselineProvider, baselineConnectionMode, baselineServiceUrl])
  useEffect(() => { setDraftTestResult(null) }, [selected, binding, newId, displayName, provider, connectionMode, serviceUrl, secretKey, secretValue])
  const selectProfile = (value: string, connection = '') => {
    if (systemDraftDirty && !window.confirm(t('product.systems.unsavedLeaveConfirm'))) return
    setSelected(value)
    setBinding(connection)
    setNewId('')
    setSecretKey('')
    setSecretValue('')
    setDraftTestResult(null)
    setMessage('')
    setError('')
  }
  const selectMode = (value: typeof connectionMode) => {
    if ((secretKey || secretValue) && !window.confirm(t('product.systems.discardCredential'))) return
    setConnectionMode(value)
    if (value === 'direct_service') setProvider('local')
    // A pending credential must never cross the managed/external service boundary.
    setSecretKey('')
    setSecretValue('')
  }
  const owner = runtimeModelOwner(profile, connectionMode)
  const direct = owner === 'service'
  const credentialKeys = connectionCredentialKeys(profile, connectionMode)
  const validId = creating ? newConnectionAllowed(connectionId, systems, profiles) : !binding || !!savedSystem
  const canSubmit = !systemFormBusy && profile && validId && (
    direct ? profile.direct_service_supported && serviceUrl.trim().length > 0 : provider === 'local' || profile.docker_available
  )
  const connectionPayload = (): SystemConnectionPayload | null => {
    if (!profile || !canSubmit) return null
    if (Boolean(secretKey) !== Boolean(secretValue.trim()) || (secretKey && !credentialKeys.includes(secretKey))) {
      setError(t('product.systems.credentialPairRequired'))
      return null
    }
    return {
      system_id: profile.system_id,
      ...(connectionId && { connection_id: connectionId }),
      display_name: displayName.trim() || profile.display_name,
      profile_id: profile.profile_id,
      profile_version: profile.profile_version,
      execution_provider: direct ? 'local' : provider,
      connection_mode: connectionMode,
      service_url: direct ? serviceUrl.trim() : null,
      logical_endpoint_ref: configured?.logical_endpoint_ref ?? profile.default_logical_endpoint,
    }
  }
  const systemMutationError = (cause: unknown) => cause instanceof ApiRequestError && cause.status === 409
    ? t('product.systems.concurrentConflict')
    : cause instanceof Error ? cause.message : String(cause)
  const save = async () => {
    const connection = connectionPayload()
    if (!connection) return
    if (savedSystem && !configured && !window.confirm(t('product.systems.replaceProfileConfirm', {
      name: savedSystem.display_name, previous: profileKey(savedSystem), next: selected,
    }))) return
    setSaving(true)
    try {
      await api.saveProductSystem(connection, secretKey ? { [secretKey]: secretValue } : {}, savedSystem?.updated_at ?? null)
      setSecretKey('')
      setSecretValue('')
      setBinding(connection.connection_id ?? '')
      setNewId('')
      setDisplayName(connection.display_name)
      setServiceUrl(connection.service_url ?? '')
      setDraftTestResult(null)
      setMessageTone('success')
      setMessage(t('product.systems.saved'))
      setError('')
      await Promise.all([refresh(), onChanged?.()])
    } catch (cause) {
      setError(systemMutationError(cause))
      if (cause instanceof ApiRequestError && cause.status === 409) await refresh()
    } finally {
      setSaving(false)
    }
  }
  const testDraft = async () => {
    const connection = connectionPayload()
    if (!connection || !window.confirm(t(testConfirmation(owner)))) return
    setTestingId('draft')
    try {
      const value = await api.testProductSystemDraft(connection, secretKey ? { [secretKey]: secretValue } : {})
      setDraftTestResult(value)
      setMessageTone(value.status === 'passed' ? 'success' : 'error')
      setMessage(t(value.status === 'passed' ? 'product.systems.draftTestPassed' : 'product.systems.draftTestFailed'))
      setError('')
    } catch (cause) {
      setDraftTestResult(null)
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setTestingId('')
    }
  }
  const testSaved = async (item: ProductSystemSummary) => {
    if (systemFormBusy) return
    if (!item.profile_available) {
      setMessageTone('error')
      setMessage(t('product.systems.profileUnavailableAction'))
      return
    }
    const savedOwner = runtimeModelOwner(configuredProfile(profiles, item), item.connection_mode)
    if (!savedOwner || !window.confirm(t(testConfirmation(savedOwner)))) return
    setTestingId(connectionKey(item))
    try {
      const value = await api.testProductSystem(connectionKey(item))
      setMessageTone(value.status === 'passed' ? 'success' : 'error')
      setMessage(t(value.status === 'passed' ? 'product.systems.savedTestPassed' : 'product.systems.savedTestFailed'))
      setError('')
    } catch (cause) {
      setError(systemMutationError(cause))
    } finally {
      await Promise.all([refresh(), onChanged?.()]).catch((cause) => setError(systemMutationError(cause)))
      setTestingId('')
    }
  }
  const remove = async (item: ProductSystemSummary) => {
    if (systemFormBusy) return
    if (!window.confirm(t('product.systems.deleteConfirm', { name: item.display_name }))) return
    setSaving(true)
    try {
      await api.deleteProductSystem(connectionKey(item), item.updated_at)
      if (item.connection_id && binding === item.connection_id) setBinding('')
      setMessageTone('success')
      setMessage(t('product.systems.deleted'))
      setError('')
    } catch (cause) {
      setError(systemMutationError(cause))
    } finally {
      await Promise.all([refresh(), onChanged?.()]).catch((cause) => setError(systemMutationError(cause)))
      setSaving(false)
    }
  }
  const credentialPurposeLabel = (environmentKey: string) => t(productSystemCredentialPurposeMessageKey(environmentKey))
  const credentialOptions = credentialKeys.map((value) => ({ value, label: credentialPurposeLabel(value) }))
  const revokeSecret = async (item: ProductSystemSummary, environmentKey: string) => {
    if (systemFormBusy) return
    const purpose = credentialPurposeLabel(environmentKey)
    if (!window.confirm(t('product.systems.revokeSecretConfirm', { name: item.display_name, purpose }))) return
    const operationKey = productSystemSecretOperationKey(connectionKey(item), environmentKey)
    setRevokingSecret(operationKey)
    setMessage('')
    setError('')
    try {
      const updated = await api.removeProductSystemSecret(connectionKey(item), environmentKey, item.updated_at)
      setSystems((current) => current.map((system) => connectionKey(system) === connectionKey(updated) ? updated : system))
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
          <SystemProfilePicker profiles={profiles} value={selected} disabled={!loaded || systemFormBusy} onChange={selectProfile} />
          {profile && <>
            <label><span>{t('product.systems.binding')}</span>
              <select value={binding} disabled={systemFormBusy} onChange={e => selectProfile(selected, e.target.value)}>
                <option value="">{t('product.systems.defaultBinding')}</option>
                {choices.filter(item => item.connection_id).map(item =>
                  <option key={item.connection_id} value={item.connection_id!}>{item.display_name} · {item.connection_id}</option>)}
                <option value=":new">{t('product.systems.createBinding')}</option>
              </select>
            </label>
            {creating && <label><span>{t('product.systems.bindingId')}</span>
              <input maxLength={128} value={newId} disabled={systemFormBusy} onChange={e => setNewId(e.target.value)}
                aria-invalid={Boolean(newId && !validId)} autoComplete="off" />
              <small>{t('product.systems.bindingHint')}</small>
            </label>}
            <label><span>{t('product.systems.name')}</span><input value={displayName} disabled={systemFormBusy} onChange={(event) => setDisplayName(event.target.value)} /></label>
            {profile.direct_service_supported && <label>
              <span>{t('product.systems.connectionMode')}</span>
              <select value={connectionMode} disabled={systemFormBusy} onChange={(event) => selectMode(event.target.value as typeof connectionMode)}>
                <option value="managed_worker">{t('product.systems.managedWorkerMode')}</option>
                <option value="direct_service">{t('product.systems.directServiceMode')}</option>
              </select>
            </label>}
            <label>
              <span>{t('product.systems.execution')}</span>
              <select value={provider} disabled={systemFormBusy || direct} onChange={(event) => setProvider(event.target.value as typeof provider)}>
                <option value="local">{t('product.systems.local')}</option>
                <option value="docker" disabled={!profile.docker_available}>{t('product.systems.docker')}</option>
              </select>
            </label>
            {direct && <label>
              <span>{t('product.systems.serviceUrl')}</span>
              <input type="url" value={serviceUrl} disabled={systemFormBusy} onChange={(event) => setServiceUrl(event.target.value)} required />
            </label>}
          </>}
        </div>
        {loaded && !profiles.length && <p className="field-note">{t('product.systems.noProfiles')}</p>}
        {profile && <>
          <p className="field-note">{t(direct ? 'product.systems.directModeBoundary' : 'product.systems.managedModeBoundary')}</p>
          <p className="field-note">{t(direct ? 'product.systems.directProfileScopeNote'
            : owner === 'worker' ? 'product.wizard.workerManaged' : 'product.systems.profileScopeNote')}</p>
          <div className="authoring-actions">
            <Button onClick={() => void save()} disabled={!canSubmit}>{saving ? t('product.systems.saving') : t('product.systems.save')}</Button>
            <Button variant="primary" onClick={() => void testDraft()} disabled={!canSubmit}>{testingId === 'draft' ? t('product.systems.testingDraft') : t('product.systems.testDraft')}</Button>
          </div>
          <p className="field-note">{t(direct ? 'product.systems.directDraftTestNote'
            : owner === 'worker' ? 'product.systems.workerDraftTestNote' : 'product.systems.draftTestNote')}</p>
          {draftTestResult && <section className="system-readiness-result" aria-live="polite">
            <header>
              <div><b>{t('product.systems.draftResult')}</b><small>{t('product.systems.testedAt', { time: draftTestResult.tested_at })}</small></div>
              <StatusBadge state={draftTestResult.status} />
            </header>
            <ReadinessChecks owner={owner} worker={draftTestResult.worker} model={draftTestResult.model} embedding={draftTestResult.embedding} />
            <code title={t('product.systems.configDigest')}>{draftTestResult.config_digest}</code>
          </section>}
        </>}
      </Surface>
      <Surface>
        <header><span>{t('product.systems.configured')}</span></header>
        {loaded && !systems.length && <Empty>{t('product.systems.empty')}</Empty>}
        <div className="resource-list resource-list--compact system-resource-list">
          {systems.map((item) => {
            const messages = item.connection_test_messages ?? {}
            const direct = item.connection_mode === 'direct_service'
            const savedOwner = runtimeModelOwner(configuredProfile(profiles, item), item.connection_mode)
            return <article key={connectionKey(item)}>
              <header><div><b>{item.display_name}{item.connection_id && ' · ' + item.connection_id}</b><small>{item.profile_id}@{item.profile_version} · {direct ? t('product.systems.directServiceMode') : t('product.systems.managedWorkerMode')} · {item.execution_provider}</small></div><StatusBadge state={!item.profile_available ? 'unavailable' : item.readiness_current ? 'passed' : item.connection_test_status} /></header>
              {direct && <p className="field-note">{t('product.systems.savedDirectBoundary', { url: item.service_url ?? '' })}</p>}
              {!item.profile_available && <p className="system-profile-unavailable" role="status">{t('product.systems.profileUnavailable')}</p>}
              <ReadinessChecks
                owner={savedOwner}
                worker={{ status: item.worker_test_status, message: messages.worker }}
                model={{ status: item.generation_model_test_status, message: messages.generation_model }}
                embedding={{ status: item.embedding_model_test_status, message: messages.embedding_model }}
              />
              <SavedSystemCredentials system={item} busyKey={revokingSecret} disabled={systemFormBusy} onRevoke={(environmentKey) => void revokeSecret(item, environmentKey)} />
              <div className="system-row-actions">
                <small>{!item.profile_available ? t('product.systems.profileUnavailableAction') : item.readiness_current ? t('product.systems.readinessCurrent') : t('product.systems.readinessStale')}</small>
                <Button variant="quiet" disabled={systemFormBusy || !item.profile_available || !savedOwner} onClick={() => void testSaved(item)}>{testingId === connectionKey(item) ? t('product.systems.testing') : t('product.systems.testSaved')}</Button>
                <Button variant="quiet" disabled={systemFormBusy} onClick={() => void remove(item)}>{t('product.systems.delete')}</Button>
              </div>
            </article>
          })}
        </div>
      </Surface>
    </div>
    {message && <p className={messageTone === 'error' ? 'product-message product-message--error' : 'product-message'} role="status">{messageTone === 'error' ? <CircleAlert size={15} /> : <CheckCircle2 size={15} />} {message}</p>}
    {error && <ErrorBanner message={error} />}
    {credentialOptions.length > 0 && <DisclosureSection title={t('product.systems.credentials')}>
      <p className="field-note">{t('product.systems.credentialsNote')}</p>
      <div className="inline-form">
        <label>
          <span>{t('product.systems.credentialKey')}</span>
          <select value={secretKey} disabled={systemFormBusy} onChange={(event) => setSecretKey(event.target.value)}>
            <option value="">{t('product.systems.selectCredential')}</option>
            {credentialOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
          </select>
        </label>
        <label><span>{t('product.systems.credentialValue')}</span>
          <input type="password" value={secretValue} disabled={systemFormBusy} onChange={(event) => setSecretValue(event.target.value)} autoComplete="new-password" />
        </label>
      </div>
    </DisclosureSection>}
  </>
}
