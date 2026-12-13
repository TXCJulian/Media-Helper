import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useState } from 'react'
import CutterPanel from '@/components/CutterPanel'
import type { CutterPersistedState } from '@/types'

vi.mock('@/components/cutter/MediaPlayer', () => ({
  default: () => <div data-testid="player" />,
}))

const api = vi.hoisted(() => ({
  fetchCutterFiles: vi.fn(),
  fetchCutterStatus: vi.fn(),
  fetchProbe: vi.fn(),
  fetchWaveform: vi.fn(),
  createJob: vi.fn(),
  fetchJson: vi.fn(),
  listJobs: vi.fn(),
}))

vi.mock('@/hooks/useDirectoryAutoRefresh', () => ({ useDirectoryAutoRefresh: () => undefined }))
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, ...api }
})

function makePersisted(): CutterPersistedState {
  const empty = {
    probe: null,
    peaks: [],
    filePath: '',
    fileId: '',
    thumbnailUrl: '',
    files: [],
    jobId: '',
    outputFiles: [],
    isLoadingFile: false,
  }
  return {
    form: {
      source: 'server',
      directory: '',
      base: 'media',
      filename: '',
      inPoint: 0,
      outPoint: 0,
      streamCopy: true,
      codec: 'libx264',
      container: 'mp4',
      outputName: '',
      audioTracks: [],
      keepQuality: false,
    },
    directories: [],
    search: '',
    serverState: { ...empty },
    uploadState: { ...empty },
  } as unknown as CutterPersistedState
}

function Harness() {
  const [persisted, setPersisted] = useState(makePersisted)
  return (
    <CutterPanel
      onLog={vi.fn()}
      onError={vi.fn()}
      onBack={vi.fn()}
      log={[]}
      error=""
      hasStarted={false}
      persisted={persisted}
      onPersistedChange={setPersisted}
    />
  )
}

const JOB = {
  job_id: 'j1',
  source: 'server',
  original_name: 'movie.mkv',
  original_path: 'Dir/movie.mkv',
  created_at: new Date().toISOString(),
  status: 'ready',
  output_files: [],
  base: 'media',
  source_file_id: 'f1',
}

const originalMatchMedia = window.matchMedia
afterEach(() => {
  window.matchMedia = originalMatchMedia
})

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  window.matchMedia = ((query: string) => ({
    matches: true,
    media: query,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia
  api.fetchCutterFiles.mockResolvedValue({ files: [] })
  api.fetchCutterStatus.mockResolvedValue({
    ffmpeg_available: true,
    ffmpeg_version: '7.1-test',
    ffmpeg_build: 'jellyfin',
    ffmpeg_path: '/x',
  })
  api.fetchJson.mockResolvedValue({ directories: [] })
  api.listJobs.mockResolvedValue({ jobs: [JOB] })
  api.fetchProbe.mockResolvedValue(null)
  api.fetchWaveform.mockResolvedValue({ peaks: [] })
})

const wideOn = () => localStorage.setItem('cutter-wide-layout', 'true')
const jobsButton = () => screen.getByRole('button', { name: 'Jobs' })

async function openDrawer() {
  fireEvent.click(jobsButton())
  return screen.findByRole('dialog', { name: 'Jobs' })
}

describe('Cutter jobs drawer', () => {
  it('jobs button only in wide mode', () => {
    render(<Harness />)
    expect(screen.queryByRole('button', { name: 'Jobs' })).toBeNull()
  })

  it('opens a dialog that lists jobs', async () => {
    wideOn()
    render(<Harness />)
    const dialog = await openDrawer()
    expect(dialog.getAttribute('aria-modal')).toBe('true')
    expect(jobsButton().getAttribute('aria-haspopup')).toBe('dialog')
    expect(await screen.findByText('movie.mkv')).toBeTruthy()
    expect(api.listJobs).toHaveBeenCalledTimes(1)
  })

  it('escape closes and restores focus', async () => {
    wideOn()
    render(<Harness />)
    jobsButton().focus()
    await openDrawer()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(document.activeElement).toBe(jobsButton())
  })

  it('backdrop and close button close', async () => {
    wideOn()
    render(<Harness />)
    await openDrawer()
    fireEvent.click(screen.getByTestId('jobs-drawer-backdrop'))
    expect(screen.queryByRole('dialog')).toBeNull()
    await openDrawer()
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('opening a job loads it and closes the drawer', async () => {
    wideOn()
    render(<Harness />)
    await openDrawer()
    await act(async () => {
      fireEvent.click(await screen.findByRole('button', { name: 'Open job settings' }))
    })
    await waitFor(() => expect(api.fetchProbe).toHaveBeenCalled())
    expect(api.fetchProbe.mock.calls[0]![0]).toBe('Dir/movie.mkv')
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('ffmpeg chip in wide header, footer pill in normal mode', async () => {
    wideOn()
    const { unmount } = render(<Harness />)
    const chip = await screen.findByText(/ffmpeg 7\.1-test/)
    expect(screen.getByTestId('panel-content').contains(chip)).toBe(false)
    expect(screen.getByText('Jellyfin build')).toBeTruthy()
    unmount()
    localStorage.clear()
    render(<Harness />)
    const pill = await screen.findByText(/ffmpeg 7\.1-test/)
    expect(screen.getByTestId('panel-content').contains(pill)).toBe(true)
  })

  it('inline job manager unchanged in normal mode', async () => {
    render(<Harness />)
    expect(screen.getByText(/^Jobs/)).toBeTruthy()
    expect(api.listJobs).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText(/^Jobs/))
    await waitFor(() => expect(api.listJobs).toHaveBeenCalledTimes(1))
  })

  it('tab keeps focus inside the drawer', async () => {
    wideOn()
    render(<Harness />)
    const dialog = await openDrawer()
    await screen.findByText('movie.mkv')
    const focusables = Array.from(
      dialog.querySelectorAll<HTMLElement>('button:not([disabled]), a[href]'),
    )
    const first = focusables[0]!
    const last = focusables[focusables.length - 1]!
    last.focus()
    fireEvent.keyDown(document, { key: 'Tab' })
    expect(document.activeElement).toBe(first)
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true })
    expect(document.activeElement).toBe(last)
  })
})
