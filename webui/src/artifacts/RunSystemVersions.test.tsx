import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { LocaleProvider } from '../i18n/LocaleProvider'
import { RunSystemVersions } from './ArtifactPages'

describe('tested system versions', () => {
  it('shows each reported system and version pair once, including full revisions and unverified identifiers', () => {
    const version = '2.1.0+git.0123456789abcdef0123456789abcdef01234567'
    const profile = {
      profile_id: 'profile-not-a-version',
      system_id: 'example',
      system_version: version,
      configuration_digest: 'sha256:configuration',
    }
    const html = renderToStaticMarkup(<LocaleProvider>
      <RunSystemVersions profiles={[
        profile,
        { ...profile, profile_id: 'same-version', configuration_digest: 'sha256:different' },
        { ...profile, system_id: 'other' },
        { ...profile, system_version: 'external-service-unverified' },
      ]} />
    </LocaleProvider>)
    expect(html).toContain('Tested system versions')
    expect(html.split(version)).toHaveLength(3)
    expect(html).toContain(`<dt>example</dt><dd><code>${version}</code>`)
    expect(html).toContain(`<dt>other</dt><dd><code>${version}</code>`)
    expect(html).toContain('<dt>example</dt><dd><code>external-service-unverified</code>')
    expect(html).not.toContain('profile-not-a-version')
    expect(html).not.toContain('sha256:')
  })

  it('does not infer a missing version', () => {
    const html = renderToStaticMarkup(<LocaleProvider><RunSystemVersions profiles={[]} /></LocaleProvider>)
    expect(html).toContain('No system version was recorded for this run.')
    expect(html).not.toContain('<code>')
  })
})
