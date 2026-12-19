import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import DirectorySelect from '@/components/ui/DirectorySelect'

describe('DirectorySelect layout', () => {
  it('lets a long directory path truncate instead of widening its container', () => {
    render(
      <DirectorySelect
        directories={[
          { path: 'Movies/A very long collection name/And a long subfolder (2013)', base: 'media' },
        ]}
        value="Movies/A very long collection name/And a long subfolder (2013)"
        base="media"
        onChange={() => undefined}
        onRefresh={() => undefined}
        isLoading={false}
        showBaseLabel
      />,
    )
    // A flex item defaults to min-width: auto (its content width), which defeats `truncate`.
    const field = screen.getByText('Directory').parentElement as HTMLElement
    expect(field.className).toContain('min-w-0')
  })
})
