import { useCallback, useEffect, useRef, useState } from 'react'
import type { LucideIcon } from 'lucide-react'
import {
  Activity,
  Beaker,
  BrainCircuit,
  Boxes,
  Database,
  ExternalLink,
  GitCompareArrows,
  Menu,
  Play,
  RefreshCw,
  ServerCog,
  X,
} from 'lucide-react'
import { api } from './api'
import { ProductDatasetsPage } from './authoring/DatasetsPage'
import { useAuthoringBackground } from './authoring/background'
import { Empty, ErrorBanner, StateMark } from './components/feedback'
import { AppShell, PageHeader, Sidebar, Toolbar } from './components/AppShell'
import {
  ArtifactCasesPage as CasesPage,
  ArtifactComparePage as ComparePage,
  ArtifactRunDetailPage as RunDetailPage,
} from './artifacts/ArtifactPages'
import { Button, IconButton, SegmentedControl, StatusBadge, Surface } from './components/primitives'
import { LLMConfigurationPage, NewEvaluationPage, OverviewPage } from './components/ProductPages'
import { ProductSystemsPage } from './systems/SystemsPage'
import { localizeEnumKey, type MessageKey } from './i18n'
import { useLocale } from './i18n/context'
import { confirmNavigation } from './navigationGuard'
import { isActiveJob, useLinkedRun, useRunHistory } from './useRunHistory'
import type {
  FormalDatasetsResponse,
  ExperimentSpec,
  JobRecord,
  RunRecordViewV2,
  SystemSummary,
  ProductSystemSummary,
} from './types'

export type NavigationPage = 'overview' | 'new-evaluation' | 'datasets' | 'systems' | 'llm' | 'experiments' | 'runs' | 'compare'
export type Page = NavigationPage | 'cases' | 'run-detail'

type NavigationGroupId = 'overview' | 'evaluation' | 'resources' | 'advanced'
const nav: Array<{ id: NavigationPage; labelKey: MessageKey; icon: LucideIcon; group: NavigationGroupId; product?: boolean }> = [
  { id: 'overview', labelKey: 'nav.overview', icon: Boxes, group: 'overview', product: true },
  { id: 'new-evaluation', labelKey: 'nav.newEvaluation', icon: Play, group: 'evaluation', product: true },
  { id: 'runs', labelKey: 'nav.runs', icon: Activity, group: 'evaluation' },
  { id: 'compare', labelKey: 'nav.compare', icon: GitCompareArrows, group: 'evaluation' },
  { id: 'datasets', labelKey: 'nav.datasets', icon: Database, group: 'resources', product: true },
  { id: 'systems', labelKey: 'nav.systems', icon: ServerCog, group: 'resources' },
  { id: 'llm', labelKey: 'nav.llm', icon: BrainCircuit, group: 'resources', product: true },
  { id: 'experiments', labelKey: 'nav.experiments', icon: Beaker, group: 'advanced' },
]

export function resolveProductAvailabilityRoute(page: Page, productEnabled: boolean): Page {
  if (productEnabled || page === 'cases' || page === 'run-detail') return page
  return nav.find((item) => item.id === page)?.product ? 'systems' : page
}

function useHashRoute() {
  const read = () => {
    const raw = window.location.hash.replace(/^#\/?/, '')
    const [path, query = ''] = raw.split('?')
    const params = new URLSearchParams(query)
    if (path === 'runs' && params.get('run')) return { page: 'run-detail' as const, params }
    const page = [...nav.map((item) => item.id), 'cases'].includes(path) ? path as NavigationPage | 'cases' : 'overview'
    return { page, params }
  }
  const [route, setRoute] = useState(read)

  useEffect(() => {
    let acceptedHash = window.location.hash
    const update = () => {
      if (!confirmNavigation()) {
        // Replace the rejected hash entry instead of assigning location.hash.
        // Assignment appends another history entry, so Back could repeatedly
        // reopen the discarded destination and prompt in a loop.
        window.history.replaceState(null, '', acceptedHash || '#/overview')
        return
      }
      acceptedHash = window.location.hash
      setRoute(read())
    }
    window.addEventListener('hashchange', update)
    if (!window.location.hash) window.location.hash = '#/overview'
    return () => window.removeEventListener('hashchange', update)
  }, [])

  const go = (page: Page, params?: Record<string, string>) => {
    const pathname = page === 'run-detail' ? 'runs' : page
    const query = params ? `?${new URLSearchParams(params)}` : ''
    window.location.hash = `#/${pathname}${query}`
  }
  const replace = (page: Page, params?: Record<string, string>) => {
    const pathname = page === 'run-detail' ? 'runs' : page
    const query = params ? `?${new URLSearchParams(params)}` : ''
    window.location.replace(`#/${pathname}${query}`)
  }
  return { ...route, go, replace }
}

function usePlatformHealth() {
  const [connected, setConnected] = useState(false)
  const [productEnabled, setProductEnabled] = useState<boolean | null>(null)
  const [healthError, setHealthError] = useState('')
  const pending = useRef<Promise<void> | null>(null)
  const checkHealth = useCallback(() => {
    if (pending.current) return pending.current
    pending.current = api.health().then(health => {
      if (health.status !== 'ok') throw new Error(health.status)
      setConnected(true)
      setProductEnabled(health.product_layer_enabled === true)
      setHealthError('')
    }).catch(cause => {
      setConnected(false)
      setHealthError(cause instanceof Error ? cause.message : String(cause))
    }).finally(() => { pending.current = null })
    return pending.current
  }, [])
  useEffect(() => {
    if (!healthError) return
    const timer = window.setInterval(() => void checkHealth(), 3000)
    return () => window.clearInterval(timer)
  }, [healthError, checkHealth])
  return { connected, productEnabled, healthError, checkHealth }
}

function usePlatformData() {
  const [formalDatasets, setFormalDatasets] = useState<FormalDatasetsResponse>({ releases: [] })
  const [systems, setSystems] = useState<SystemSummary[]>([])
  const [experiments, setExperiments] = useState<ExperimentSpec[]>([])
  const { pollError, refreshHistory, ...history } = useRunHistory()
  const [error, setError] = useState('')
  const { connected, productEnabled, healthError, checkHealth } = usePlatformHealth()
  const [loading, setLoading] = useState(true)
  const refreshInFlight = useRef<Promise<void> | null>(null)
  const addExperiments = useCallback((records: ExperimentSpec[]) => {
    setExperiments(current => {
      const byId = new Map(current.map(item => [item.experiment_id, item]))
      for (const item of records) byId.set(item.experiment_id, item)
      return [...byId.values()]
    })
  }, [])

  const refreshCatalogs = useCallback(() => {
    // Share slow catalog reads without blocking an independent health check.
    if (refreshInFlight.current) return refreshInFlight.current
    const request = (async () => {
      try {
        const formalDatasetsRequest = api.formalDatasets().then((value) => {
          setFormalDatasets(value)
          return value
        })
        const systemsRequest = api.systems().then((value) => {
          setSystems(value)
          return value
        })
        const experimentsRequest = api.experiments().then(addExperiments)
        const catalogs = await Promise.allSettled([
          formalDatasetsRequest, systemsRequest, experimentsRequest, refreshHistory(),
        ])
        const partialFailures = catalogs
          .filter((result): result is PromiseRejectedResult => result.status === 'rejected')
          .map((result) => result.reason instanceof Error ? result.reason.message : String(result.reason))
        setError(partialFailures.join(' · '))
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : String(cause))
      } finally {
        setLoading(false)
      }
    })()
    refreshInFlight.current = request
    void request.finally(() => {
      if (refreshInFlight.current === request) refreshInFlight.current = null
    })
    return request
  }, [addExperiments, refreshHistory])

  const refresh = useCallback(async () => {
    await Promise.all([checkHealth(), refreshCatalogs()])
  }, [checkHealth, refreshCatalogs])

  useEffect(() => {
    void refresh()
  }, [refresh])

  useEffect(() => {
    if (pollError) void checkHealth()
  }, [pollError, checkHealth])

  const disconnected = useRef(false)
  useEffect(() => {
    if (healthError) disconnected.current = true
    if (!connected || !disconnected.current || loading) return
    disconnected.current = false
    if (error) void refreshCatalogs()
  }, [connected, error, healthError, loading, refreshCatalogs])

  return {
    formalDatasets, systems, experiments, addExperiments, ...history, error: error || pollError, healthError,
    connected, productEnabled: productEnabled === true, loading: loading || productEnabled === null, refresh,
  }
}

export default function App() {
  const route = useHashRoute()
  const data = usePlatformData()
  const authoring = useAuthoringBackground(data.productEnabled)
  const { locale, setLocale, t } = useLocale()
  const [reviewRefresh, setReviewRefresh] = useState(0)
  const requestedRun = route.page === 'cases' || route.page === 'run-detail' ? route.params.get('run') : null
  const missingRun = !data.loading && requestedRun && !data.runs.some(run => run.run_id === requestedRun)
  const linked = useLinkedRun(missingRun ? requestedRun : null, reviewRefresh, data.loadRun)
  const [mobileNav, setMobileNav] = useState(false)
  const [productSystems, setProductSystems] = useState<ProductSystemSummary[]>([])
  const refreshProductSystems = useCallback(async () => {
    if (!data.productEnabled) { setProductSystems([]); return }
    setProductSystems(await api.productSystems())
  }, [data.productEnabled])
  const activeJobs = data.jobs.filter(isActiveJob).length
  const availablePage = data.loading ? route.page : resolveProductAvailabilityRoute(route.page, data.productEnabled)
  const activePage: NavigationPage = availablePage === 'run-detail' || availablePage === 'cases' ? 'runs' : availablePage
  const activeItem = nav.find((item) => item.id === activePage)!
  const pageTitle = availablePage === 'run-detail'
    ? t('page.runDetail.title')
    : availablePage === 'cases'
      ? t('nav.cases')
      : t(activeItem.labelKey)

  useEffect(() => {
    void refreshProductSystems().catch(() => setProductSystems([]))
  }, [data.formalDatasets.releases.length, refreshProductSystems])

  useEffect(() => {
    if (!data.loading) {
      const destination = resolveProductAvailabilityRoute(route.page, data.productEnabled)
      if (destination !== route.page) route.replace(destination)
    }
  }, [data.loading, data.productEnabled, route.page])

  return <AppShell
    sidebar={<Sidebar open={mobileNav}>
      <div className="sidebar__top">
        <div className="app-mark" aria-hidden="true">R/E</div>
        <div><strong>{t('app.product')}</strong></div>
        <IconButton className="sidebar__close" label={t('toolbar.closeNavigation')} onClick={() => setMobileNav(false)}><X size={16} /></IconButton>
      </div>
      <nav aria-label={t('toolbar.openNavigation')}>
        <NavigationGroup group="overview" label={t('nav.overview')} activePage={activePage} go={route.go} close={() => setMobileNav(false)} productEnabled={data.productEnabled} />
        <NavigationGroup group="evaluation" label={t('nav.evaluation')} activePage={activePage} go={route.go} close={() => setMobileNav(false)} productEnabled={data.productEnabled} />
        <NavigationGroup group="resources" label={t('nav.resources')} activePage={activePage} go={route.go} close={() => setMobileNav(false)} productEnabled={data.productEnabled} />
        <NavigationGroup group="advanced" label={t('nav.advanced')} activePage={activePage} go={route.go} close={() => setMobileNav(false)} productEnabled={data.productEnabled} />
      </nav>
      <div className="sidebar__footer"><StatusBadge state={data.connected ? 'ok' : 'unavailable'} /><span>{data.connected ? t('connection.online') : t('connection.offline')}</span></div>
    </Sidebar>}
    toolbar={<Toolbar>
      <IconButton className="toolbar__menu" label={t('toolbar.openNavigation')} onClick={() => setMobileNav(true)}><Menu size={18} /></IconButton>
      <div className="toolbar__title">
        <span className="toolbar__crumb">{t('app.product')}<span aria-hidden="true">/</span>{t(activeItem.labelKey)}{availablePage === 'run-detail' && <><span aria-hidden="true">/</span>{t('page.runDetail.title')}</>}</span>
        <h1>{pageTitle}</h1>
      </div>
      <div className="toolbar__actions">
        <span className="toolbar-stat">{t('toolbar.runs', { count: data.runCount })}</span>
        <span className="toolbar-stat">{t('toolbar.activeEvaluations', { count: activeJobs })}</span>
        {authoring.activeCount > 0 && <span className="toolbar-stat toolbar-stat--authoring">{t('toolbar.activeAuthoringJobs', { count: authoring.activeCount })}</span>}
        <IconButton label={t('toolbar.refresh')} onClick={() => {
          setReviewRefresh(current => current + 1)
          void Promise.allSettled([data.refresh(), authoring.refreshCatalog(true)])
        }}><RefreshCw size={16} /></IconButton>
        <SegmentedControl label={t('toolbar.language')} value={locale} onChange={setLocale} options={[
          { value: 'zh-CN', label: t('toolbar.chinese') },
          { value: 'en-US', label: t('toolbar.english') },
        ]} />
      </div>
    </Toolbar>}
  >
    {data.healthError
      ? <p role="alert" className="connection-interrupted">{t('connection.reconnecting')}</p>
      : data.error && <ErrorBanner message={t('common.platformApi', { message: data.error })} />}
    {data.loading || linked.pending ? <Loading /> : linked.error ? <ErrorBanner message={linked.error} /> : <fieldset className="page-content" disabled={!data.connected}>
      {availablePage === 'overview' && data.productEnabled && <OverviewPage formalDatasets={data.formalDatasets} systems={productSystems} runs={data.runCount} onNewEvaluation={() => route.go('new-evaluation')} onAddDataset={() => route.go('datasets')} onAddSystem={() => route.go('systems')} />}
      {availablePage === 'new-evaluation' && data.productEnabled && <NewEvaluationPage
        formalDatasets={data.formalDatasets}
        jobs={data.jobs}
        onJobObserved={job => {
          data.updateJob(job)
          data.addExperiments([job.experiment])
        }}
        onQueued={() => route.go('runs')}
      />}
      {availablePage === 'datasets' && data.productEnabled && <ProductDatasetsPage formalDatasets={data.formalDatasets} refresh={data.refresh} authoringDatasets={authoring.datasets} authoringJobs={authoring.snapshots} authoringReconciling={authoring.reconcilingDatasetIds} authoringCatalogError={authoring.catalogError} refreshAuthoring={authoring.refreshCatalog} observeAuthoringJobs={authoring.observeJobLists} setForegroundAuthoringDataset={authoring.setForegroundDatasetId} />}
      {availablePage === 'systems' && (data.productEnabled ? <ProductSystemsPage onChanged={refreshProductSystems} /> : <SystemsPage systems={data.systems} />)}
      {availablePage === 'llm' && data.productEnabled && <LLMConfigurationPage />}
      {availablePage === 'experiments' && <ExperimentsPage experiments={data.experiments} />}
      {availablePage === 'runs' && <RunsPage runs={data.runs} jobs={data.jobs} nextJobs={data.nextJobs} updateJob={data.updateJob} go={route.go} />}
      {availablePage === 'run-detail' && <RunDetailPage key={route.params.get('run')} reviewRefresh={reviewRefresh} runId={route.params.get('run') || ''} runs={data.runs} go={route.go} onRenamed={data.updateRunName} />}
      {availablePage === 'cases' && <CasesPage reviewRefresh={reviewRefresh} runs={data.runs} initialRun={route.params.get('run') || ''} go={route.go} replace={route.replace} />}
      {availablePage === 'compare' && <ComparePage runs={data.runs} />}
      {(availablePage === 'runs' || availablePage === 'compare') && <HistoryButton next={data.nextRuns} label="page.runs.moreRuns" />}
    </fieldset>}
  </AppShell>
}

function NavigationGroup({ group, label, activePage, go, close, productEnabled }: {
  group: NavigationGroupId
  label: string
  activePage: NavigationPage
  go: (page: Page, params?: Record<string, string>) => void
  close: () => void
  productEnabled: boolean
}) {
  const { t } = useLocale()
  const items = nav.filter((item) => item.group === group && (productEnabled || !item.product))
  if (!items.length) return null
  return <div className="sidebar__group">
    <span className="sidebar__label">{label}</span>
    {items.map((item) => {
      const Icon = item.icon
      return <button key={item.id} className={activePage === item.id ? 'sidebar-item sidebar-item--active' : 'sidebar-item'} onClick={() => { go(item.id); close() }}><Icon size={16} aria-hidden="true" /><span>{t(item.labelKey)}</span></button>
    })}
  </div>
}

function PageIntro({ titleKey, descriptionKey: _descriptionKey, actions }: { titleKey: MessageKey; descriptionKey?: MessageKey; actions?: React.ReactNode }) {
  const { t } = useLocale()
  return <PageHeader title={t(titleKey)} actions={actions} />
}

function SystemsPage({ systems }: { systems: SystemSummary[] }) {
  const { t } = useLocale()
  return <><PageIntro titleKey="page.systems.title" descriptionKey="page.systems.description" /><div className="system-grid">{systems.map((system) => <Surface className="system-card" key={system.system_id}><div className="system-card__mark"><ServerCog size={17} /><span>{system.adapter_id}</span></div><h3>{system.system_id}</h3><p>{system.description || t('page.systems.defaultDescription')}</p><dl><dt>{t('page.systems.factory')}</dt><dd>{system.adapter_factory}</dd><dt>{t('page.systems.python')}</dt><dd>{system.python_executable}</dd><dt>{t('page.systems.timeout')}</dt><dd>{t('page.systems.seconds', { value: system.request_timeout_seconds })}</dd><dt>{t('page.systems.environmentKeys')}</dt><dd>{system.environment_keys.join(', ') || t('page.systems.none')}</dd></dl></Surface>)}</div>{!systems.length && <Empty>{t('page.systems.empty')}</Empty>}</>
}

function ExperimentsPage({ experiments }: { experiments: ExperimentSpec[] }) {
  const { t } = useLocale()
  return <><PageIntro titleKey="page.experiments.title" descriptionKey="page.experiments.description" /><Surface tone="inset"><p>{t('page.experiments.readOnly')}</p></Surface><div className="experiment-list">{experiments.map((experiment) => { const repetitions = experiment.repetitions === 1 ? t('page.experiments.repetitions', { count: experiment.repetitions }) : t('page.experiments.repetitionsPlural', { count: experiment.repetitions }); return <Surface key={experiment.experiment_id}><div><span className="eyebrow">{experiment.adapter_id} / {t('page.experiments.seed', { value: experiment.seed })}</span><h3>{experiment.display_name?.trim() || experiment.experiment_id}</h3><p>{t('page.experiments.bundleSummary', { id: experiment.dataset_release_id.slice(0, 12), repetitions })}</p></div><code>{JSON.stringify({ query: experiment.query_config, metrics: experiment.metric_config }, null, 2)}</code></Surface> })}</div>{!experiments.length && <Empty>{t('page.experiments.empty')}</Empty>}</>
}

function runTitle(run: Pick<RunRecordViewV2, 'display_name' | 'experiment_id'>): string {
  return run.display_name?.trim() || run.experiment_id
}

type NextPage = ReturnType<typeof useRunHistory>['nextJobs']

function HistoryButton({ next, label }: { next: NextPage; label: MessageKey }) {
  const { t } = useLocale()
  if (!next) return null
  return <>
    <Button disabled={next.busy} onClick={() => void next.more()}>{t(label)}</Button>
    {next.error && <ErrorBanner message={next.error} />}
  </>
}

function JobRow({ job, updateJob }: { job: JobRecord; updateJob: (job: JobRecord) => void }) {
  const { t } = useLocale()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const cancel = async () => {
    setBusy(true)
    setError('')
    try {
      updateJob(await api.cancelJob(job.job_id))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setBusy(false)
    }
  }
  return <div>
    <StateMark state={job.status} /><span>{job.experiment.display_name?.trim() || job.experiment.experiment_id}</span>
    {isActiveJob(job) && <Button variant="quiet" disabled={busy || job.status === 'cancelling'} onClick={() => void cancel()}>{t('common.cancel')}</Button>}
    {job.error && <small>{job.error}</small>}
    {error && <ErrorBanner message={error} />}
  </div>
}

function RunsPage({ runs, jobs, nextJobs, updateJob, go }: {
  runs: RunRecordViewV2[]
  jobs: JobRecord[]
  nextJobs: NextPage
  updateJob: (job: JobRecord) => void
  go: (page: Page, params?: Record<string, string>) => void
}) {
  const { t, formatDate } = useLocale()
  return <>
    <PageIntro titleKey="page.runs.title" descriptionKey="page.runs.description" />
    {!!jobs.length && <Surface className="job-tape" tone="inset">
      {jobs.map(job => <JobRow key={job.job_id} job={job} updateJob={updateJob} />)}
      <HistoryButton next={nextJobs} label="page.runs.moreJobs" />
    </Surface>}
    <Surface className="runs-navigator">{runs.map((run) => { const statusKey = localizeEnumKey(run.state); return <button key={run.run_id} className="runs-navigator__row" onClick={() => go('run-detail', { run: run.run_id })}><span><StateMark state={run.state} /><span><strong>{runTitle(run)}</strong><small>{run.adapter_id} · {formatDate(run.started_at ?? run.created_at)}</small></span></span><span className="runs-navigator__cases">{run.state === 'completed' ? 'Artifact 2.0' : statusKey ? t(statusKey) : run.state}</span><ExternalLink size={15} aria-hidden="true" /></button> })}</Surface>
    {!runs.length && <Empty>{t('page.runs.empty')}</Empty>}
  </>
}

function Loading() { const { t } = useLocale(); return <div className="loading"><Boxes size={22} /><span>{t('loading.artifacts')}</span><i /></div> }
