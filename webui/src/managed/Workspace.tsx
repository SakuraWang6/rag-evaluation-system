import { useCallback, useEffect, useState } from 'react'
import { flushSync } from 'react-dom'
import { Activity, ArrowRight, BookLock, CircleUserRound, Globe2, RefreshCw, ShieldCheck } from 'lucide-react'
import { retryableRead, sameSubject } from './access'
import { api } from './client'
import { Approvals, Custody } from './Governance'
import { ReviewPanel } from './ReviewPanel'
import { Notice, SessionContext, shortId, useCopy, useRead, type ActiveSession } from './shared'
import type { Session, Study } from './types'

function Development() {
  const { m, code } = useCopy()
  const [cursors, setCursors] = useState<string[]>([])
  const cursor = cursors.at(-1)
  const load = useCallback((signal: AbortSignal) => api.jobs(cursor, signal), [cursor])
  const { data, failed } = useRead(load, 10000)
  const [id, select] = useState<string>()
  const next = data?.next_cursor
  const previousPage = cursor && <button type="button" onClick={() => setCursors(cursors.slice(0, -1))}>
    {m('previousPage')}
  </button>
  if (!data) return <>{previousPage}<Notice failed={failed} /></>
  const active = data.items.find(item => item.run_id === id) ?? data.items[0]
  if (!active) return <>{previousPage}<Notice text={m('empty')} /></>
  return <div className="columns">
    <nav className="index" aria-label={m('runs')}>
      <h2>{m('runs')}<span>{data.items.length}</span></h2>
      {previousPage}
      {data.items.map(item => <button type="button" key={item.job_id} onClick={() => select(item.run_id)}
        aria-current={item === active} title={item.run_id}>
        <span><small>{m('run')}</small><code>{shortId(item.run_id)}</code></span>
        <ArrowRight size={16} />
      </button>)}
      {next && <button type="button" onClick={() => setCursors([...cursors, next])}>{m('nextPage')}</button>}
    </nav>
    <div className="paper">
      <ReviewPanel key={active.run_id} target={{ kind: 'run', id: active.run_id }} />
      {active.reason_code && <p className="notice">{code(active.reason_code)}</p>}
    </div>
  </div>
}

function Studies({ session, studies }: { session: Session; studies: Study[] }) {
  const { m } = useCopy()
  const [id, select] = useState<string>()
  const current = studies.find(item => item.study_id === id) ?? studies[0]
  if (!current) return <Notice text={m('empty')} />
  return <div className="columns">
    <nav className="index" aria-label={m('studies')}>
      <h2>{m('studies')}<span>{studies.length}</span></h2>
      {studies.map(item => <button type="button" title={item.study_id} key={item.study_id}
        onClick={() => select(item.study_id)} aria-current={item === current}>
        <span><small>{item.owned ? m('study') : m('shared')}</small><code>{shortId(item.study_id)}</code></span>
        <ArrowRight size={16} />
      </button>)}
    </nav>
    <div className="paper">
      <ReviewPanel key={current.study_id} target={{ kind: 'study', id: current.study_id }}
        study={current} session={session} />
    </div>
  </div>
}

function Research({ session }: { session: Session }) {
  const { m } = useCopy()
  const { data, failed } = useRead(api.studies, 15000)
  const [view, select] = useState<'runs' | 'studies'>()
  if (!data) return <Notice failed={failed} />
  const selected = view ?? (data.items.length ? 'studies' : 'runs')
  return <>
    <div className="title">
      <h1>{m('desk')}</h1>
      <nav className="toggle">
        <button type="button" aria-pressed={selected === 'runs'} onClick={() => select('runs')}>
          <Activity size={16} />{m('runs')}
        </button>
        <button type="button" aria-pressed={selected === 'studies'} onClick={() => select('studies')}>
          <BookLock size={16} />{m('studies')}
        </button>
      </nav>
    </div>
    {selected === 'runs' ? <Development /> : <Studies session={session} studies={data.items} />}
  </>
}

export function Workspace() {
  const { m, code, t, locale, setLocale } = useCopy()
  const [cycle, reset] = useState(0)
  const [active, setActive] = useState<ActiveSession>()
  const session = active?.session
  const [failed, setFailed] = useState(false)
  function refresh() {
    setActive(undefined)
    setFailed(false)
    reset(previous => previous + 1)
  }
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let generation = 0
    function clear() {
      generation++
      clearTimeout(timer)
      flushSync(() => setActive(undefined))
    }
    function invalidate() {
      if (controller.signal.aborted) return
      // Supersede any older global check as well as the mounted study.
      clear()
      setFailed(true)
      timer = setTimeout(check, 15000)
    }
    async function check() {
      if (document.hidden) return
      const seq = ++generation
      clearTimeout(timer)
      try {
        const me = await api.session(controller.signal)
        if (controller.signal.aborted || seq !== generation) return
        if (!me.subject_id || !['researcher', 'approver', 'custodian'].includes(me.role)) throw new Error()
        setActive(current => current && sameSubject(current.session, me) ? current : { session: me, invalidate })
        setFailed(false)
        timer = setTimeout(check, 15000)
      } catch (error) {
        if (!controller.signal.aborted && seq === generation) {
          setActive(undefined)
          setFailed(true)
          // A temporary outage drops the entire restricted tree. A fresh
          // session check can rebuild it, without restoring any open report.
          if (retryableRead(error)) timer = setTimeout(check, 15000)
        }
      }
    }
    const visibility = () => { if (document.hidden) clear(); else void check() }
    const restore = () => { clear(); void check() }
    // Drop the whole tree before the browser can restore it from session history.
    window.addEventListener('pagehide', clear)
    window.addEventListener('pageshow', restore)
    window.addEventListener('popstate', restore)
    window.addEventListener('focus', check)
    document.addEventListener('visibilitychange', visibility)
    void check()
    return () => {
      controller.abort()
      clearTimeout(timer)
      window.removeEventListener('pagehide', clear)
      window.removeEventListener('pageshow', restore)
      window.removeEventListener('popstate', restore)
      window.removeEventListener('focus', check)
      document.removeEventListener('visibilitychange', visibility)
    }
  }, [cycle])
  return <>
    <header className="mast"><div>
      <div className="brand"><span className="mark" aria-hidden="true"><i /><i /><i /></span>
        <strong>{t('app.product')}</strong><span>{m('secure')}</span>
        {import.meta.env.VITE_SYNTHETIC_DEMO === '1' && <b className="demo-label">{code('SYNTHETIC')}</b>}
      </div>
      <div className="account">
        {session && <span><CircleUserRound size={16} />{session.subject_id} · {code(session.role)}</span>}
        <button type="button" title={t('toolbar.language')} onClick={() => setLocale(locale === 'en-US' ? 'zh-CN' : 'en-US')}>
          <Globe2 size={16} />{locale === 'en-US' ? '中文' : 'EN'}
        </button>
        <button type="button" onClick={refresh} title={m('reload')} aria-label={m('reload')}><RefreshCw size={16} /></button>
      </div>
    </div></header>
    <main key={session && JSON.stringify([session.role, session.subject_id, cycle])}>
      {!session ? <Notice failed={failed} text={failed ? m('noSession') : undefined} />
        : session.role === 'researcher' ? <SessionContext value={active}><Research session={session} /></SessionContext>
          : session.role === 'custodian' ? <Custody /> : <Approvals session={session} />}
    </main>
    <footer><ShieldCheck size={15} />{m('secure')}<span>RAG Evaluation</span></footer>
  </>
}
