import { createContext, useContext, useEffect, useState } from 'react'
import { AlertTriangle, LoaderCircle, ShieldCheck } from 'lucide-react'
import { useLocale } from '../i18n/context'
import type { MessageKey } from '../i18n'
import { verifySession } from './access'
import type { Session } from './types'

export type ActiveSession = { session: Session; invalidate: () => void }
export const SessionContext = createContext<ActiveSession | undefined>(undefined)

export function useDisclosedRead<T>(read: (signal: AbortSignal) => Promise<T>, denied: (error: unknown) => void) {
  const active = useContext(SessionContext)
  const [result, set] = useState<{ source: typeof read; owner: ActiveSession; value: T }>()
  useEffect(() => {
    if (!active) return
    const controller = new AbortController()
    const { signal } = controller
    async function load(owner: ActiveSession) {
      try {
        const value = await read(signal)
        await verifySession(owner.session, signal)
        if (!signal.aborted) set({ source: read, owner, value })
      } catch (error) {
        if (!signal.aborted) denied(error)
      }
    }
    void load(active)
    return () => controller.abort()
  }, [active, read, denied])
  return result?.source === read && result.owner === active ? result.value : undefined
}

type ReviewKey = MessageKey extends infer K ? K extends `review.${infer S}` ? S : never : never

export function useCopy() {
  const locale = useLocale()
  const m = (name: ReviewKey) => locale.t(`review.${name}`)
  const code = (value: string) => {
    const key = ('review.code.' + value) as MessageKey
    const label = locale.t(key)
    return label === key ? value : label
  }
  const numeric = (v?: number | null) => typeof v === 'number' && Number.isFinite(v)
  const percent = (v?: number | null, digits = 2) => numeric(v) ? locale.formatPercent(v!, digits) : locale.t('common.unknown')
  const points = (v?: number | null, digits = 2) => numeric(v) ? locale.formatNumber(v! * 100, {
    maximumFractionDigits: digits, signDisplay: 'exceptZero',
  }) + ' pp' : locale.t('common.unavailable')
  return { ...locale, m, code, percent, points }
}

export function useRead<T>(load: (signal: AbortSignal) => Promise<T>, refreshMs?: number) {
  const [state, set] = useState<{ source?: typeof load; data?: T; failed?: boolean }>({})
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let timer: ReturnType<typeof setTimeout>
    async function refresh() {
      try {
        const data = await load(signal)
        if (!signal.aborted) set({ data, source: load })
      } catch {
        if (!signal.aborted) set({ failed: true, source: load })
      }
      if (refreshMs && !signal.aborted) timer = setTimeout(refresh, refreshMs)
    }
    void refresh()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [load, refreshMs])
  return state.source === load ? state : { data: undefined, failed: false }
}

export function Notice({ failed, text }: { failed?: boolean; text?: string }) {
  const { m } = useCopy()
  const Icon = failed ? AlertTriangle : text ? ShieldCheck : LoaderCircle
  return <p role={failed ? 'alert' : 'status'} className={failed ? 'notice warning' : 'notice'}>
    <Icon size={19} className={!failed && !text ? 'spin' : ''} />{text || m(failed ? 'failed' : 'waiting')}
  </p>
}

export function Reference({ value }: { value?: string | null }) {
  const { t } = useCopy()
  return <code className="ref" title={value || undefined}>{value || t('common.unknown')}</code>
}

export function shortId(value: string) {
  return value.length > 16 ? value.slice(0, 8) + '…' + value.slice(-5) : value
}
