import { describe, expect, it } from 'vitest'

import { distinctAcceptedAnswers } from './DatasetsPage'

describe('formal answer presentation', () => {
  it('hides accepted values that repeat the canonical answer after normalization', () => {
    expect(distinctAcceptedAnswers({
      canonical: '安全审计',
      accepted_values: [' 安全审计 ', '审计控制', '审计控制'],
    })).toEqual(['审计控制'])
  })

  it('excludes values matching any member of a canonical set', () => {
    expect(distinctAcceptedAnswers({
      canonical: ['HTTP', 'HTTPS'],
      accepted_values: ['http', 'ＨＴＴＰＳ', 'TLS'],
    })).toEqual(['TLS'])
  })
})
