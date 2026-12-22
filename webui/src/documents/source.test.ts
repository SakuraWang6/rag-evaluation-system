import { afterEach, describe, expect, it, vi } from 'vitest'

import { downloadDocumentSource, loadNativeDocumentHtml } from './source'

describe('document source requests', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('downloads the original document through a checked same-origin request', async () => {
    const click = vi.fn()
    const remove = vi.fn()
    const append = vi.fn()
    const revokeObjectURL = vi.fn()
    const link = { href: '', download: '', style: { display: '' }, click, remove }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, blob: vi.fn().mockResolvedValue({}) }))
    vi.stubGlobal('document', { createElement: vi.fn().mockReturnValue(link), body: { append } })
    vi.stubGlobal('URL', { createObjectURL: vi.fn().mockReturnValue('blob:source'), revokeObjectURL })
    vi.stubGlobal('window', { setTimeout: (callback: () => void) => { callback(); return 1 } })

    await downloadDocumentSource('/api/source', 'original.docx')

    expect(link).toMatchObject({ href: 'blob:source', download: 'original.docx', style: { display: 'none' } })
    expect(append).toHaveBeenCalledWith(link)
    expect(click).toHaveBeenCalledOnce()
    expect(remove).toHaveBeenCalledOnce()
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:source')
  })

  it('does not report a download when the source request fails', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404 }))

    await expect(downloadDocumentSource('/api/missing', 'missing.docx')).rejects.toThrow('download failed (404)')
  })

  it('rejects native document error pages instead of displaying them in the reader', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 422 }))

    await expect(loadNativeDocumentHtml('/api/document/native')).rejects.toThrow('native document failed (422)')
  })
})
