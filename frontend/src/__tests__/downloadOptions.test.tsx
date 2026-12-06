import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import DownloadOptions from '@/components/downloader/DownloadOptions'
import type { DownloadForm } from '@/types'

const baseForm: DownloadForm = {
  url: '',
  type: 'audio',
  codec: 'auto',
  format: 'auto',
  quality: 'best',
  output_dir: '',
  base: '',
  auto_start: true,
  sub_folder: '',
  custom_prefix: '',
  custom_filename: '',
  item_limit: 0,
  normalize_loudness: false,
  loudness_target: -18,
}

function renderOptions(patch: Partial<DownloadForm> = {}) {
  const onChange = vi.fn()
  render(
    <DownloadOptions
      form={{ ...baseForm, ...patch }}
      onChange={onChange}
      directories={[]}
      onRefreshDirectories={() => {}}
      isRefreshingDirectories={false}
      search=""
      onSearchChange={() => {}}
    />,
  )
  fireEvent.click(screen.getByText('Advanced Options'))
  return onChange
}

describe('DownloadOptions loudness normalization', () => {
  it('shows the normalize toggle for audio', () => {
    renderOptions({ type: 'audio' })
    expect(screen.getByRole('switch', { name: /normalize loudness/i })).toBeTruthy()
  })

  it('hides the normalize toggle for thumbnails', () => {
    renderOptions({ type: 'thumbnail' })
    expect(screen.queryByRole('switch', { name: /normalize loudness/i })).toBeNull()
  })

  it('shows the normalize toggle for video', () => {
    renderOptions({ type: 'video' })
    expect(screen.getByRole('switch', { name: /normalize loudness/i })).toBeTruthy()
  })

  it('toggling calls onChange', () => {
    const onChange = renderOptions()
    fireEvent.click(screen.getByRole('switch', { name: /normalize loudness/i }))
    expect(onChange).toHaveBeenCalledWith({ normalize_loudness: true })
  })

  it('hides the target field when disabled', () => {
    renderOptions({ normalize_loudness: false })
    expect(screen.queryByLabelText(/target \(lufs\)/i)).toBeNull()
  })

  it('shows the target field and hint when enabled', () => {
    renderOptions({ normalize_loudness: true })
    const input = screen.getByLabelText(/target \(lufs\)/i) as HTMLInputElement
    expect(input.value).toBe('-18')
    expect(screen.getByText(/audio will be re-encoded/i)).toBeTruthy()
  })

  it('sends a typed target', () => {
    const onChange = renderOptions({ normalize_loudness: true })
    fireEvent.change(screen.getByLabelText(/target \(lufs\)/i), { target: { value: '-16' } })
    expect(onChange).toHaveBeenCalledWith({ loudness_target: -16 })
  })

  it('clearing the target never submits 0', () => {
    const onChange = renderOptions({ normalize_loudness: true })
    fireEvent.change(screen.getByLabelText(/target \(lufs\)/i), { target: { value: '' } })
    for (const [patch] of onChange.mock.calls) {
      expect(patch).not.toEqual({ loudness_target: 0 })
    }
  })
})

describe('DownloadOptions loudness target input', () => {
  it('backspacing the field to empty never sends an out-of-range target', () => {
    const onChange = renderOptions({ normalize_loudness: true })
    const input = screen.getByLabelText(/target \(lufs\)/i)
    for (const value of ['-1', '-', '']) fireEvent.change(input, { target: { value } })
    const sent = onChange.mock.calls.map(([p]) => p.loudness_target).filter((v) => v !== undefined)
    for (const v of sent) {
      expect(v).toBeGreaterThanOrEqual(-30)
      expect(v).toBeLessThanOrEqual(-5)
    }
  })

  it('ignores a positive target typed without the minus', () => {
    const onChange = renderOptions({ normalize_loudness: true })
    fireEvent.change(screen.getByLabelText(/target \(lufs\)/i), { target: { value: '18' } })
    expect(onChange).not.toHaveBeenCalledWith({ loudness_target: 18 })
  })

  it('restores the last valid target when the field is left invalid', () => {
    renderOptions({ normalize_loudness: true })
    const input = screen.getByLabelText(/target \(lufs\)/i) as HTMLInputElement
    fireEvent.change(input, { target: { value: '' } })
    fireEvent.blur(input)
    expect(input.value).toBe('-18')
  })
})
