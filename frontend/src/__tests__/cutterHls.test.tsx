import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useState } from 'react'
import CutterPanel from '@/components/CutterPanel'
import type { CutterPersistedState, ProbeResult } from '@/types'

const player = vi.hoisted(() => ({
  props: [] as Array<{
    source: { kind: string; url: string }
    hlsAudioStreamIndex: number | null
    onDirectPlaybackFailed: () => void
    mediaKey?: string
  }>,
}))

vi.mock('@/components/cutter/MediaPlayer', () => ({
  default: (props: (typeof player.props)[number]) => {
    player.props.push(props)
    return <div data-testid="player" data-kind={props.source.kind} data-url={props.source.url} />
  },
}))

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
    can_remux_tracks: true,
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

// jsdom has no scrollIntoView; the audio track dropdown scrolls its focus.
Element.prototype.scrollIntoView = () => undefined

beforeEach(() => {
  vi.clearAllMocks()
  player.props.length = 0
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

const lastProps = () => player.props[player.props.length - 1]!

describe('CutterPanel HLS source selection', () => {
  it('uses an HLS source when the probe says needs_hls', async () => {
    probes['a.mkv'] = probe({ needs_hls: true })
    render(<Harness />)
    await openFile('a.mkv')
    expect(screen.getByTestId('player').dataset.kind).toBe('hls')
    expect(screen.getByTestId('player').dataset.url).toBe('/cutter/hls/fid-a.mkv/master.m3u8')
    expect(screen.getByText(/Preview is converted on the fly/)).toBeTruthy()
  })

  it('uses a direct source when needs_hls is false, with no note or transcode buttons', async () => {
    probes['a.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    expect(screen.getByTestId('player').dataset.kind).toBe('direct')
    expect(screen.queryByText(/Preview is converted on the fly/)).toBeNull()
    for (const label of ['Transcode Audio Only', 'Full Transcode', 'Use Original Playback']) {
      expect(screen.queryByText(label)).toBeNull()
    }
  })

  it('shows no transcode buttons for HLS files either', async () => {
    probes['a.mkv'] = probe({ needs_hls: true, needs_transcoding: true })
    render(<Harness />)
    await openFile('a.mkv')
    for (const label of ['Transcode Audio Only', 'Full Transcode', 'Use Original Playback']) {
      expect(screen.queryByText(label)).toBeNull()
    }
  })

  it('switches to HLS after a direct failure and resets for the next file', async () => {
    probes['a.mkv'] = probe()
    probes['b.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    expect(screen.getByTestId('player').dataset.kind).toBe('direct')

    act(() => lastProps().onDirectPlaybackFailed())
    await waitFor(() => expect(screen.getByTestId('player').dataset.kind).toBe('hls'))

    fireEvent.click(screen.getByText('b.mkv'))
    await waitFor(() => expect(screen.getByTestId('player').dataset.url).toContain('fid-b.mkv'))
    expect(screen.getByTestId('player').dataset.kind).toBe('direct')
  })

  it('maps the selected audio track to its position for HLS', async () => {
    probes['a.mkv'] = probe({ needs_hls: true })
    render(<Harness />)
    await openFile('a.mkv')
    expect(lastProps().hlsAudioStreamIndex).toBe(0)
  })

  it('keeps the remux URL for a non-default track on a direct file', async () => {
    probes['a.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    expect(screen.getByTestId('player').dataset.url).toBe('/cutter/stream/fid-a.mkv')
    expect(lastProps().hlsAudioStreamIndex).toBeNull()
  })

  it('passes the file id as the media key, so a source switch keeps the position', async () => {
    probes['a.mkv'] = probe()
    render(<Harness />)
    await openFile('a.mkv')
    expect(lastProps().mediaKey).toBe('fid-a.mkv')
  })
})

async function pickTrack(label: RegExp) {
  fireEvent.click(screen.getByRole('button', { name: /Track 1:/ }))
  fireEvent.click(screen.getByRole('option', { name: label }))
}

describe('CutterPanel non-default audio track (I1)', () => {
  it('switches a file the remux cannot serve to HLS and selects the track there', async () => {
    probes['a.mkv'] = probe({ can_remux_tracks: false })
    render(<Harness />)
    await openFile('a.mkv')
    expect(screen.getByTestId('player').dataset.kind).toBe('direct')

    await pickTrack(/Track 2:/)
    await waitFor(() => expect(screen.getByTestId('player').dataset.kind).toBe('hls'))
    expect(screen.getByTestId('player').dataset.url).toBe('/cutter/hls/fid-a.mkv/master.m3u8')
    expect(lastProps().hlsAudioStreamIndex).toBe(1)
    expect(lastProps().mediaKey).toBe('fid-a.mkv')
  })

  it('stays on HLS when the default track is picked again', async () => {
    probes['a.mkv'] = probe({ can_remux_tracks: false })
    render(<Harness />)
    await openFile('a.mkv')
    await pickTrack(/Track 2:/)
    await waitFor(() => expect(screen.getByTestId('player').dataset.kind).toBe('hls'))
    fireEvent.click(screen.getByRole('button', { name: /Track 2:/ }))
    fireEvent.click(screen.getByRole('option', { name: /Track 1:/ }))
    await waitFor(() => expect(lastProps().hlsAudioStreamIndex).toBe(0))
    expect(screen.getByTestId('player').dataset.kind).toBe('hls')
  })

  it('treats a probe without the flag as not remuxable', async () => {
    const p = probe()
    delete (p as Partial<ProbeResult>).can_remux_tracks
    probes['a.mkv'] = p
    render(<Harness />)
    await openFile('a.mkv')
    await pickTrack(/Track 2:/)
    await waitFor(() => expect(screen.getByTestId('player').dataset.kind).toBe('hls'))
  })

  it('keeps the remux path for a file the remux can serve', async () => {
    probes['a.mkv'] = probe({ can_remux_tracks: true })
    render(<Harness />)
    await openFile('a.mkv')
    await pickTrack(/Track 2:/)
    await waitFor(() =>
      expect(screen.getByTestId('player').dataset.url).toBe('/cutter/stream/fid-a.mkv?audio_stream=2'),
    )
    expect(screen.getByTestId('player').dataset.kind).toBe('direct')
  })

  it('resets to direct playback for the next file', async () => {
    probes['a.mkv'] = probe({ can_remux_tracks: false })
    probes['b.mkv'] = probe({ can_remux_tracks: false })
    render(<Harness />)
    await openFile('a.mkv')
    await pickTrack(/Track 2:/)
    await waitFor(() => expect(screen.getByTestId('player').dataset.kind).toBe('hls'))
    fireEvent.click(screen.getByText('b.mkv'))
    await waitFor(() => expect(screen.getByTestId('player').dataset.url).toContain('fid-b.mkv'))
    expect(screen.getByTestId('player').dataset.kind).toBe('direct')
  })
})
