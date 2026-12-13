import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import CutterPanel from '@/components/CutterPanel'
import type { CutterPersistedState, ProbeResult } from '@/types'

const player = vi.hoisted(() => ({
  mounts: 0,
  props: [] as Array<{
    wide?: boolean
    source: { kind: string; url: string }
    hlsAudioStreamIndex: number | null
    onDirectPlaybackFailed: () => void
    controlsExtra?: ReactNode
    footer?: ReactNode
    previewBadge?: string
  }>,
}))

vi.mock('@/components/cutter/MediaPlayer', () => ({
  default: function MockPlayer(props: (typeof player.props)[number]) {
    player.props.push(props)
    useEffect(() => {
      player.mounts += 1
    }, [])
    return (
      <div
        data-testid="player"
        data-kind={props.source.kind}
        data-url={props.source.url}
        data-wide={String(!!props.wide)}
      >
        <div data-testid="player-extra">{props.controlsExtra}</div>
        <div data-testid="player-footer">{props.footer}</div>
      </div>
    )
  },
}))

// Viewport media query: matches (>= 1280px) unless a test says otherwise.
const mq = { matches: true, listeners: new Set<() => void>() }
const originalMatchMedia = window.matchMedia
function setViewportWide(matches: boolean) {
  act(() => {
    mq.matches = matches
    mq.listeners.forEach((l) => l())
  })
}

const api = vi.hoisted(() => ({
  fetchCutterFiles: vi.fn(),
  fetchCutterStatus: vi.fn(),
  fetchProbe: vi.fn(),
  fetchWaveform: vi.fn(),
  createJob: vi.fn(),
  fetchJson: vi.fn(),
}))

vi.mock('@/hooks/useDirectoryAutoRefresh', () => ({ useDirectoryAutoRefresh: () => undefined }))
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, ...api }
})

function probe(overrides: Partial<ProbeResult> = {}): ProbeResult {
  return {
    duration: 100,
    video_codec: 'h264',
    audio_codec: 'aac',
    container: 'mp4',
    bitrate: 1,
    video_bitrate: 1,
    width: 1920,
    height: 1080,
    display_aspect_ratio: '16:9',
    sample_rate: 48000,
    needs_transcoding: false,
    needs_hls: false,
    audio_streams: [
      {
        index: 1,
        codec: 'aac',
        language: 'eng',
        title: '',
        channels: 2,
        sample_rate: 48000,
        bit_rate: 1,
      },
      {
        index: 2,
        codec: 'aac',
        language: 'deu',
        title: '',
        channels: 2,
        sample_rate: 48000,
        bit_rate: 1,
      },
    ],
    ...overrides,
  }
}

function makePersisted(): CutterPersistedState {
  return {
    form: {
      source: 'server',
      directory: 'Dir',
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
    serverState: {
      probe: null,
      peaks: [],
      filePath: '',
      fileId: '',
      thumbnailUrl: '',
      files: [
        { name: 'a.mkv', status: 'ready', output_files: [] },
        { name: 'b.mkv', status: 'ready', output_files: [] },
      ],
      jobId: '',
      outputFiles: [],
      isLoadingFile: false,
    },
    uploadState: {
      probe: null,
      peaks: [],
      filePath: '',
      fileId: '',
      thumbnailUrl: '',
      files: [],
      jobId: '',
      outputFiles: [],
      isLoadingFile: false,
    },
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

const probes: Record<string, ProbeResult> = {}

afterEach(() => {
  window.matchMedia = originalMatchMedia
})

beforeEach(() => {
  vi.clearAllMocks()
  player.props.length = 0
  player.mounts = 0
  mq.matches = true
  mq.listeners.clear()
  window.matchMedia = ((query: string) => ({
    get matches() {
      return mq.matches
    },
    media: query,
    addEventListener: (_: string, l: () => void) => mq.listeners.add(l),
    removeEventListener: (_: string, l: () => void) => mq.listeners.delete(l),
  })) as unknown as typeof window.matchMedia
  localStorage.clear()
  for (const k of Object.keys(probes)) delete probes[k]
  api.fetchCutterFiles.mockResolvedValue({
    files: [
      { name: 'a.mkv', status: 'ready', output_files: [] },
      { name: 'b.mkv', status: 'ready', output_files: [] },
    ],
  })
  api.fetchCutterStatus.mockResolvedValue({
    ffmpeg_available: true,
    ffmpeg_version: 't',
    ffmpeg_build: 'standard',
    ffmpeg_path: '/x',
  })
  api.fetchJson.mockResolvedValue({ directories: [{ path: 'Dir', base: 'media' }] })
  api.createJob.mockImplementation(async (path: string) => ({
    job_id: `job-${path}`,
    file_id: `fid-${path.split('/').pop()}`,
  }))
  api.fetchProbe.mockImplementation(async (path: string) => probes[path.split('/').pop()!])
  api.fetchWaveform.mockResolvedValue({ peaks: [] })
})

async function openFile(name: string) {
  fireEvent.click(await screen.findByText(name))
  await waitFor(() => expect(screen.getByTestId('player')).toBeTruthy())
}

const container = () => screen.getByTestId('panel-root')
const col = (name: 'files' | 'player' | 'export') => screen.getByTestId(`cutter-col-${name}`)
const cols = () => (['files', 'player', 'export'] as const).map(col)
const lastProps = () => player.props[player.props.length - 1]!
const toggle = () => screen.getByRole('button', { name: 'Wide layout' })

describe('CutterPanel wide layout', () => {
  it('defaults to off with the 1100px cap', async () => {
    render(<Harness />)
    expect(container().style.maxWidth).toBe('1100px')
    expect(toggle().getAttribute('aria-pressed')).toBe('false')
  })

  it('toggles to full width and persists the choice', async () => {
    render(<Harness />)
    fireEvent.click(toggle())
    expect(container().style.height).toBe('100dvh')
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    expect(localStorage.getItem('cutter-wide-layout')).toBe('true')
    fireEvent.click(toggle())
    expect(container().style.maxWidth).toBe('1100px')
    expect(localStorage.getItem('cutter-wide-layout')).toBe('false')
  })

  it('starts wide when the stored value is "true"', async () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    render(<Harness />)
    expect(container().style.height).toBe('100dvh')
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
  })

  it('ignores other stored values and a throwing localStorage', async () => {
    localStorage.setItem('cutter-wide-layout', '1')
    const { unmount } = render(<Harness />)
    expect(container().style.maxWidth).toBe('1100px')
    unmount()
    const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('denied')
    })
    render(<Harness />)
    expect(container().style.maxWidth).toBe('1100px')
    spy.mockRestore()
  })

  it('passes wide through to the player', async () => {
    probes['a.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    expect(screen.getByTestId('player').dataset.wide).toBe('false')
    fireEvent.click(toggle())
    expect(screen.getByTestId('player').dataset.wide).toBe('true')
  })

  it('normal mode renders wrappers as display contents', () => {
    render(<Harness />)
    for (const c of cols()) expect(c.className).toContain('contents')
  })

  it('wide mode renders three columns', () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    render(<Harness />)
    for (const c of cols()) expect(c.className.split(' ')).not.toContain('contents')
    expect(within(col('files')).getByText('Source')).toBeTruthy()
  })

  it('wide falls back below 1280px', () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    mq.matches = false
    render(<Harness />)
    for (const c of cols()) expect(c.className).toContain('contents')
    expect(container().style.height).toBe('')
  })

  it('does not remount the player', async () => {
    probes['a.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    fireEvent.click(toggle())
    setViewportWide(false)
    setViewportWide(true)
    fireEvent.click(screen.getByRole('button', { name: 'Hide files' }))
    fireEvent.click(screen.getByRole('button', { name: 'Show files' }))
    fireEvent.click(toggle())
    expect(player.mounts).toBe(1)
  })

  it('files collapse persists', async () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    const { unmount } = render(<Harness />)
    await screen.findByText('a.mkv')
    fireEvent.click(screen.getByRole('button', { name: 'Hide files' }))
    expect(localStorage.getItem('cutter-wide-files-collapsed')).toBe('true')
    expect(screen.getByText('a.mkv').closest('.hidden')).toBeTruthy()
    unmount()
    render(<Harness />)
    expect(screen.getByRole('button', { name: 'Show files' })).toBeTruthy()
    expect((await screen.findByText('a.mkv')).closest('.hidden')).toBeTruthy()
  })

  it('audio select and trim move into the player', async () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    probes['a.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    expect(lastProps().controlsExtra).toBeTruthy()
    expect(lastProps().footer).toBeTruthy()
    expect(
      screen.getByTestId('player-extra').querySelector('[aria-haspopup="listbox"]'),
    ).toBeTruthy()
    expect(within(screen.getByTestId('player-footer')).getAllByText('In').length).toBeGreaterThan(0)
    expect(screen.queryByText('Preview Audio Track')).toBeNull()
  })

  it('hls file gets a badge, not the note', async () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    probes['a.mkv'] = probe({ needs_hls: true })
    render(<Harness />)
    await openFile('a.mkv')
    expect(screen.queryByText(/converted on the fly/)).toBeNull()
    expect(lastProps().previewBadge).toMatch(/converted on the fly/)
  })

  it('upload tab in wide mode', async () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    render(<Harness />)
    fireEvent.click(screen.getByRole('radio', { name: 'Upload' }))
    expect(within(col('files')).getByText(/Drag & drop a file/)).toBeTruthy()
    expect(screen.queryByText('Directory')).toBeNull()
  })

  it('empty state', () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    render(<Harness />)
    expect(within(col('player')).getByText('Pick a file on the left')).toBeTruthy()
  })

  it('log fills in wide mode', () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    render(<Harness />)
    const log = within(col('export')).getByText('Output').closest('.glass') as HTMLElement
    expect(log.className).not.toContain('mt-6')
  })

  it('wide columns scroll instead of clipping', () => {
    localStorage.setItem('cutter-wide-layout', 'true')
    render(<Harness />)
    for (const c of cols()) {
      expect(c.className).toContain('overflow-y-auto')
      expect(c.className.split(' ')).not.toContain('overflow-hidden')
    }
  })

  it('wide audio track list opens upward', async () => {
    // jsdom has no scrollIntoView; the list calls it for the focused option.
    Element.prototype.scrollIntoView = () => undefined
    localStorage.setItem('cutter-wide-layout', 'true')
    probes['a.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    const trigger = screen
      .getByTestId('player-extra')
      .querySelector('[aria-haspopup="listbox"]') as HTMLElement
    fireEvent.click(trigger)
    expect(screen.getByRole('listbox').className).toContain('bottom-full')
  })
})
