import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { localeStorageKey, resolveLocale, translate, type Locale } from './index'
import { LocaleContext, type LocaleContextValue } from './context'

function browserLocales(): string[] {
  if (typeof navigator === 'undefined') return []
  return navigator.languages?.length ? [...navigator.languages] : [navigator.language]
}

function savedLocale(): string | null {
  try { return window.localStorage.getItem(localeStorageKey) } catch { return null }
}

export function LocaleProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<Locale>(() => resolveLocale(savedLocale(), browserLocales()))
  const setLocale = (nextLocale: Locale) => setLocaleState(nextLocale)

  useEffect(() => {
    try { window.localStorage.setItem(localeStorageKey, locale) } catch { /* Storage can be unavailable in private contexts. */ }
    document.documentElement.lang = locale
    document.title = translate(locale, 'app.title')
  }, [locale])

  const value = useMemo<LocaleContextValue>(() => ({
    locale,
    setLocale,
    t: (key, values) => translate(locale, key, values),
    formatDate: (date) => new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(date)),
    formatNumber: (number, options) => new Intl.NumberFormat(locale, options).format(number),
    formatPercent: (number, maximumFractionDigits = 0) => new Intl.NumberFormat(locale, { style: 'percent', maximumFractionDigits }).format(number),
  }), [locale])

  return <LocaleContext.Provider value={value}>{children}</LocaleContext.Provider>
}
