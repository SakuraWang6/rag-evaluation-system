let activeMessage = ''

export function setNavigationGuard(message: string | null) {
  activeMessage = message ?? ''
}

export function confirmNavigation(): boolean {
  return !activeMessage || window.confirm(activeMessage)
}
