import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import EncoderJobCard from '@/components/encoder/EncoderJobCard'
import { sourceMedium } from '@/components/encoder/sourceMedium'
import type { EncoderJob } from '@/types'

function job(facts: Record<string, unknown>): EncoderJob {
  return {
    job_id: 'encode-1',
    source_path: '/media/Movies/Demo.mkv',
    stage: 'pending',
    progress: 0,
    preset_name: null,
    rule_id: null,
    error: null,
    error_code: null,
    remote_job_id: null,
    output_path: null,
    facts,
    original_size: null,
    encoded_size: null,
    saved_bytes: null,
    has_log: false,
    created_at: '2026-08-17T08:00:00Z',
    updated_at: '2026-08-17T08:01:00Z',
  }
}

function renderCard(facts: Record<string, unknown>) {
  return render(<EncoderJobCard job={job(facts)} onApprove={vi.fn()} onDelete={vi.fn()} />)
}

describe('sourceMedium', () => {
  it.each([
    [{ width: 3840, height: 2160 }, 'uhd'],
    [{ width: 3840, height: 1600 }, 'uhd'],
    [{ width: 1920, height: 1080 }, 'bluray'],
    [{ width: 1920, height: 800 }, 'bluray'],
    [{ width: 1280, height: 720 }, 'bluray'],
    [{ width: 720, height: 576 }, 'dvd'],
    [{ width: 720, height: 480 }, 'dvd'],
    [{ height: 2160 }, 'uhd'],
    [{}, null],
    [{ width: 'x', height: null }, null],
  ])('classifies %j as %s', (facts, expected) => {
    expect(sourceMedium(facts)).toBe(expected)
  })
})

describe('EncoderJobCard source colors', () => {
  afterEach(() => {
    delete window.__MEDIA_HELPER_CONFIG__
  })

  it('leaves the card untinted when the setting is off', () => {
    const { container } = renderCard({ width: 1920, height: 1080 })
    expect(container.querySelector('article')?.className).not.toMatch(/source-/)
    expect(screen.queryByText('Blu-ray')).toBeNull()
  })

  it.each([
    [{ width: 3840, height: 2160 }, 'source-uhd', 'UHD Blu-ray'],
    [{ width: 1920, height: 1080 }, 'source-bluray', 'Blu-ray'],
    [{ width: 720, height: 576 }, 'source-dvd', 'DVD'],
  ])('tints a %j source with %s when enabled', (facts, className, label) => {
    window.__MEDIA_HELPER_CONFIG__ = { encoderSourceColors: true }
    const { container } = renderCard(facts)
    expect(container.querySelector('article')?.classList.contains(className)).toBe(true)
    expect(screen.getByText(label)).toBeTruthy()
  })

  it('stays untinted for an unprobed file even when enabled', () => {
    window.__MEDIA_HELPER_CONFIG__ = { encoderSourceColors: true }
    const { container } = renderCard({})
    expect(container.querySelector('article')?.className).not.toMatch(/source-/)
  })
})
