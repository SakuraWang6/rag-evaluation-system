import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { RequestError } from './client'
import { FormControls } from './Governance'
import { createSubmission, type BatchWrite, type Submission } from './submission'

function controls(batch: BatchWrite | undefined, state: Submission) {
  return renderToStaticMarkup(<LocaleProvider>
    <FormControls batch={batch} label="Submit" done={vi.fn()} state={state}>
      <select aria-label="Decision"><option>Approve</option><option>Reject</option></select>
    </FormControls>
  </LocaleProvider>)
}

function delayedSave() {
  let finish!: (result: string) => void
  const response = new Promise<string>(resolve => { finish = resolve })
  const save = vi.fn((_signal: AbortSignal) => response)
  const updates: Submission[] = []
  const update = (state: Submission) => updates.push(state)
  return { finish, save, updates, update }
}

afterEach(() => vi.unstubAllGlobals())

describe.each([
  { locale: 'en-US', stop: 'Stop waiting', stopped: 'Stopped waiting', timeout: 'approval request timed out',
    caution: 'server may still approve execution', verify: 'Check the recorded decision', refresh: 'Refresh decision',
    freezing: 'Freezing the report', history: 'Check recorded versions' },
  { locale: 'zh-CN', stop: '停止等待', stopped: '已停止等待', timeout: '批准请求超时',
    caution: '服务器仍可能批准执行', verify: '核对已记录的审批决定', refresh: '刷新审批决定',
    freezing: '正在冻结报告', history: '核对已记录的版本' },
])('batch writes in $locale', copy => {
  it('locks the decision selector and duplicate approvals until a fresh read after stopping', async () => {
    vi.stubGlobal('navigator', { languages: [copy.locale] })
    const form = createSubmission()
    const { finish, save, updates, update } = delayedSave()
    const submitted = form.submit('approval', save, update)
    await form.submit('approval', save, update)
    expect(save).toHaveBeenCalledOnce()
    const pending = updates[0]
    if (pending.phase !== 'pending') throw new Error('Expected pending approval')
    const waiting = controls('approval', pending)
    expect(waiting).toMatch(/<fieldset disabled="">.*<select.*<button type="submit" disabled="".*<\/fieldset>/)
    expect(waiting).toContain('</fieldset><div class="row">')
    for (const message of ['125', copy.stop, copy.caution]) expect(waiting).toContain(message)
    expect(waiting).not.toContain(copy.freezing)
    pending.stop()
    pending.stop()
    expect(save.mock.calls[0][0].aborted).toBe(true)
    expect(updates[1]).toEqual({ phase: 'verify', message: 'approvalStopped' })
    finish('APPROVED')
    await submitted
    expect(updates).toHaveLength(2)
    const stopped = controls('approval', updates[1])
    for (const message of [copy.stopped, copy.caution, copy.verify, copy.refresh]) expect(stopped).toContain(message)
    expect(stopped).not.toMatch(/APPROVED|type="submit"|<select/)
    await form.submit('approval', save, update)
    expect(save).toHaveBeenCalledOnce()
  })

  it('distinguishes approval timeouts and a lost response from report and freeze errors', async () => {
    vi.stubGlobal('navigator', { languages: [copy.locale] })
    for (const error of [new RequestError(408), new RequestError(504), new RequestError(504, 'REPORT_TIMEOUT'),
      new TypeError('private detail')]) {
      const states: Submission[] = []
      await createSubmission().submit('approval', async () => { throw error }, state => states.push(state))
      const html = controls('approval', states[1])
      if (error instanceof RequestError) expect(html).toContain(copy.timeout)
      for (const message of [copy.caution, copy.verify, copy.refresh]) expect(html).toContain(message)
      expect(html).not.toMatch(/private detail|report|freeze|冻结|报告|type="submit"/)
    }
  })

  it('keeps the freeze notice distinct and ordinary writes short', () => {
    vi.stubGlobal('navigator', { languages: [copy.locale] })
    const pending = { phase: 'pending', stop: vi.fn() } as const
    expect(controls('freeze', pending)).toContain(copy.freezing)
    expect(controls('freeze', { phase: 'failed', message: 'waitStopped' })).toContain(copy.history)
    expect(controls(undefined, pending)).not.toContain(copy.stop)
  })
})

it('ignores late approvals after switching registrations and never replays a saved decision', async () => {
  const former = createSubmission()
  const { finish, save, updates, update } = delayedSave()
  const approval = former.submit('approval', save, update)
  former.clear()
  expect(save.mock.calls[0][0].aborted).toBe(true)
  const current = createSubmission()
  const reject = vi.fn(async () => 'REJECTED')
  await current.submit(undefined, reject, update)
  finish('APPROVED')
  await approval
  await current.submit(undefined, reject, update)
  expect(reject).toHaveBeenCalledOnce()
  expect(updates.map(state => state.phase)).toEqual(['pending', 'pending', 'saved'])
  expect(updates.at(-1)).toEqual({ phase: 'saved', receipt: 'REJECTED' })
})

it('stops waiting on a freeze immediately without letting a late response replace its notice', async () => {
  const form = createSubmission()
  const { finish, save, updates, update } = delayedSave()
  const request = form.submit('freeze', save, update)
  const pending = updates[0]
  if (pending.phase !== 'pending') throw new Error('Expected pending freeze')
  pending.stop()
  expect(updates.at(-1)).toEqual({ phase: 'failed', message: 'waitStopped' })
  finish('old-digest')
  await request
  expect(updates).toHaveLength(2)
})
