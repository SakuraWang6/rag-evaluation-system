import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { Workspace } from './Workspace'
import './managed.css'

createRoot(document.getElementById('root')!).render(
  <StrictMode><LocaleProvider><Workspace /></LocaleProvider></StrictMode>,
)
