import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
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
describe('Cutter jobs in wide mode', () => {
  it('lists jobs under the output log in the export column', async () => {
    wideOn()
    render(<Harness />)
    const exportCol = screen.getByTestId('cutter-col-export')
    const jobsHeader = within(exportCol).getByText(/^Jobs/)
    const output = within(exportCol).getByText('Output')
    expect(
      output.compareDocumentPosition(jobsHeader) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    fireEvent.click(jobsHeader)
    expect(await within(exportCol).findByText('movie.mkv')).toBeTruthy()
  })

  it('no jobs drawer or header jobs button', () => {
    wideOn()
    render(<Harness />)
    expect(document.querySelector('[aria-haspopup="dialog"]')).toBeNull()
  })

  it('opening a job from the export column loads it', async () => {
    wideOn()
    render(<Harness />)
    fireEvent.click(within(screen.getByTestId('cutter-col-export')).getByText(/^Jobs/))
    const open = await screen.findByRole('button', { name: 'Open job settings' })
    await act(async () => {
      fireEvent.click(open)
    })
    await waitFor(() => expect(api.fetchProbe).toHaveBeenCalled())
    expect(api.fetchProbe.mock.calls[0]![0]).toBe('Dir/movie.mkv')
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
})
