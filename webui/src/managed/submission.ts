import { reportError, RequestError, type ReportErrorCode } from './client'

export type BatchWrite = 'approval' | 'freeze'
export type Submission =
  | { phase: 'pending'; stop: () => void }
  | { phase: 'saved'; receipt: string }
  | { phase: 'verify'; message: 'approvalStopped' | 'approvalTimeout' | 'approvalUnconfirmed' }
  | { phase: 'failed'; message: 'waitStopped' | 'writeError' | `code.${ReportErrorCode}` }

function failure(batch: BatchWrite | undefined, error: unknown): Submission {
  if (batch === 'approval') {
    if (error instanceof RequestError && (error.status === 408 || error.status === 504)) {
      return { phase: 'verify', message: 'approvalTimeout' }
    }
    if (!(error instanceof RequestError) || (error.status >= 500 && !error.code)) {
      return { phase: 'verify', message: 'approvalUnconfirmed' }
    }
  }
  const code = reportError(error)
  return { phase: 'failed', message: code ? `code.${code}` : 'writeError' }
}

// One owner per mounted form. Lock synchronously, before a second submit event
// can reach the handler or React has committed the disabled fieldset.
export function createSubmission() {
  let active: AbortController | undefined
  return {
    async submit(batch: BatchWrite | undefined, save: (signal: AbortSignal) => Promise<string>,
      update: (state: Submission) => void) {
      if (active) return
      const request = new AbortController()
      active = request
      function stop() {
        if (active !== request || request.signal.aborted) return
        request.abort()
        if (batch === 'approval') {
          update({ phase: 'verify', message: 'approvalStopped' })
        } else {
          active = undefined
          update({ phase: 'failed', message: 'waitStopped' })
        }
      }
      update({ phase: 'pending', stop })
      let receipt: string
      try {
        receipt = await save(request.signal)
      } catch (error) {
        if (active !== request || request.signal.aborted) return
        const state = failure(batch, error)
        // An approval may have committed. Refresh the decision before another write.
        if (state.phase === 'failed') active = undefined
        update(state)
        return
      }
      if (active === request && !request.signal.aborted) update({ phase: 'saved', receipt })
    },
    clear() {
      active?.abort()
      active = undefined
    },
  }
}
