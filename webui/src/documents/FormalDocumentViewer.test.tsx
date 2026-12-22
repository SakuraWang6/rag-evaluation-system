import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'

import { FormalDocumentViewer } from './FormalDocumentViewer'
import { LocaleProvider } from '../i18n/LocaleProvider'
import type { FormalDocumentView } from '../types'

it('opens on the requested evidence and renders only its page and adjacent pages', () => {
  const view: FormalDocumentView = {
    document_id: 'sample',
    filename: 'sample.docx',
    blocks: Array.from({ length: 5 }, (_, index) => ({
      block_id: `block-${index}`,
      kind: 'paragraph',
      text: `paragraph-${index}`,
      document_order: index + 1,
      object_ids: [`object-${index}`],
      cells: [],
      heading_level: null,
      page_break_before: index > 0,
      list_level: null,
    })),
  }

  const markup = renderToStaticMarkup(
    <LocaleProvider>
      <FormalDocumentViewer
        view={view}
        evidenceIds={['object-2']}
        onBack={() => undefined}
        sourceUrl="/source"
        nativeUrl="/native"
      />
    </LocaleProvider>,
  )

  expect(markup).toContain('paragraph-1')
  expect(markup).toContain('paragraph-2')
  expect(markup).toContain('paragraph-3')
  expect(markup).not.toContain('paragraph-0')
  expect(markup).not.toContain('paragraph-4')
  expect(markup.match(/formal-document-block--highlighted/g)).toHaveLength(1)
})
