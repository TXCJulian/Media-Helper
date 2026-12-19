import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import type { ComponentProps } from 'react'

import MediaPlayer from '@/components/cutter/MediaPlayer'

const hlsMock = vi.hoisted(() => {
  type Handler = (event: string, data: unknown) => void
  class FakeHls {
    static supported = true
    static instances: FakeHls[] = []
    static isSupported() {
      return FakeHls.supported
    }
    static Events = {
      ERROR: 'hlsError',
      MANIFEST_PARSED: 'hlsManifestParsed',
      AUDIO_TRACKS_UPDATED: 'hlsAudioTracksUpdated',
    }
    static ErrorTypes = {
      MEDIA_ERROR: 'mediaError',
      NETWORK_ERROR: 'networkError',
      OTHER_ERROR: 'otherError',
    }
    config: unknown
    handlers: Record<string, Handler[]> = {}
    loadSource = vi.fn()
    attachMedia = vi.fn()
    destroy = vi.fn()
    recoverMediaError = vi.fn()
    audioTracks = [{ name: 'a' }, { name: 'b' }, { name: 'c' }]
    audioTrack = 0
    constructor(config?: unknown) {
      this.config = config
      FakeHls.instances.push(this)
    }
    on(event: string, handler: Handler) {
      ;(this.handlers[event] ??= []).push(handler)
    }
    off() {}
    emit(event: string, data: unknown) {
      for (const h of this.handlers[event] ?? []) h(event, data)
    }
  }
  return { FakeHls }
})

vi.mock('hls.js', () => ({ default: hlsMock.FakeHls }))
const FakeHls = hlsMock.FakeHls

function baseProps(overrides: Partial<ComponentProps<typeof MediaPlayer>> = {}) {
  return {
    source: { kind: 'direct' as const, url: '/cutter/stream/demo' },
    hlsAudioStreamIndex: null,
    onDirectPlaybackFailed: () => undefined,
    isVideo: true,
    peaks: [0.1, 0.2, 0.3],
    duration: 120,
    inPoint: 0,
    outPoint: 60,
    onInPointChange: () => undefined,
    onOutPointChange: () => undefined,
    thumbnailUrl: '/thumb.jpg',
    ...overrides,
  }
}

// jsdom does not implement ResizeObserver, canvas context, or media playback primitives.
globalThis.ResizeObserver = class ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
} as unknown as typeof globalThis.ResizeObserver

// Return a proxy that accepts any property access / method call.
const noop = () => undefined
const canvasCtxHandler: ProxyHandler<Record<string, unknown>> = {
  get(_target, prop) {
    if (prop === 'measureText') return () => ({ width: 0 })
    if (prop === 'createLinearGradient') return () => new Proxy({}, canvasCtxHandler)
    if (prop === 'canvas') return { width: 0, height: 0 }
    return noop
  },
  set() {
    return true
  },
}
HTMLCanvasElement.prototype.getContext = (() =>
  new Proxy({}, canvasCtxHandler)) as unknown as typeof HTMLCanvasElement.prototype.getContext

Object.defineProperty(HTMLMediaElement.prototype, 'pause', {
  configurable: true,
  value: () => undefined,
})
Object.defineProperty(HTMLMediaElement.prototype, 'load', {
  configurable: true,
  value: () => undefined,
})

beforeEach(() => {
  FakeHls.instances.length = 0
  FakeHls.supported = true
})

const HLS_URL = '/cutter/hls/demo/master.m3u8'
const hlsSource = { kind: 'hls' as const, url: HLS_URL }

describe('MediaPlayer', () => {
  it('shows the error UI when media load fails', () => {
    const { container } = render(<MediaPlayer {...baseProps()} />)
    fireEvent.error(container.querySelector('video') as HTMLVideoElement)
    expect(screen.getByText(/Playback failed|not supported|could not/i)).toBeTruthy()
  })

  it('resets error on source change', () => {
    const { container, rerender } = render(<MediaPlayer {...baseProps()} />)

    fireEvent.error(container.querySelector('video') as HTMLVideoElement)
    expect(container.textContent).toMatch(/Playback failed/)

    rerender(
      <MediaPlayer
        {...baseProps({ source: { kind: 'direct', url: '/cutter/stream/demo?audio_stream=2' } })}
      />,
    )
    expect(container.textContent).not.toMatch(/Playback failed/)
  })

  it('uses source video aspect ratio when dimensions are available', () => {
    const { container } = render(
      <MediaPlayer
        {...baseProps({
          videoWidth: 1920,
          videoHeight: 800,
        })}
      />,
    )

    const video = container.querySelector('video')
    expect(video).toBeTruthy()
    expect(video?.getAttribute('style')).toContain('aspect-ratio: 1920 / 800')
  })

  it('updates aspect ratio from loaded transcoded video metadata', () => {
    const { container } = render(
      <MediaPlayer
        {...baseProps({
          videoWidth: 720,
          videoHeight: 576,
        })}
      />,
    )

    const video = container.querySelector('video') as HTMLVideoElement | null
    expect(video).toBeTruthy()
    Object.defineProperty(video, 'videoWidth', { configurable: true, value: 1920 })
    Object.defineProperty(video, 'videoHeight', { configurable: true, value: 804 })
    fireEvent.loadedMetadata(video as HTMLVideoElement)

    expect(video?.getAttribute('style')).toContain('aspect-ratio: 1920 / 804')
  })

  it('prefers source display aspect ratio over raw dimensions before metadata loads', () => {
    const { container } = render(
      <MediaPlayer
        {...baseProps({
          sourceAspectRatio: '16 / 9',
          videoWidth: 720,
          videoHeight: 576,
        })}
      />,
    )

    const video = container.querySelector('video')
    expect(video).toBeTruthy()
    expect(video?.getAttribute('style')).toContain('aspect-ratio: 16 / 9')
  })

  it('clips the bottom edge of the video inside a rounded wrapper', () => {
    // Hardware decoders pad frames to 16-row blocks (812 -> 816, 1080 -> 1088).
    // When Chrome scales the video to a fractional height it can blend those
    // uninitialised rows into the last visible line: random coloured pixels
    // along the bottom edge. Hanging the video 3px below an overflow-hidden
    // wrapper keeps that line out of view; the wrapper carries the rounding
    // so the bottom corners stay rounded.
    const { container } = render(<MediaPlayer {...baseProps()} />)

    const video = container.querySelector('video')
    const wrapper = video?.parentElement
    expect(video?.className).toContain('-mb-[3px]')
    expect(wrapper?.className).toContain('overflow-hidden')
    expect(wrapper?.className).toContain('rounded-xl')
  })
})

describe('trim bounds with an unset out point', () => {
  // A job saved without cut_settings reopens with outPoint = 0. enforceTrimBounds
  // compared `currentTime >= outPoint - tolerance`, which is always true at 0, so
  // every timeupdate seeked back to the in point — and each seek on a
  // preload="none" element with nothing buffered issues a fresh range request.
  // That was the ~10 requests/second storm after a transcode finished.
  it('does not seek when the out point is zero', () => {
    const { container } = render(<MediaPlayer {...baseProps({ outPoint: 0, inPoint: 0 })} />)
    const video = container.querySelector('video') as HTMLVideoElement

    let seeks = 0
    let time = 5
    Object.defineProperty(video, 'currentTime', {
      configurable: true,
      get: () => time,
      set: (v: number) => {
        seeks += 1
        time = v
      },
    })

    fireEvent.timeUpdate(video)
    fireEvent.timeUpdate(video)
    fireEvent.timeUpdate(video)

    expect(seeks).toBe(0)
  })

  it('still loops back to the in point once a real out point is reached', () => {
    const { container } = render(<MediaPlayer {...baseProps({ inPoint: 2, outPoint: 10 })} />)
    const video = container.querySelector('video') as HTMLVideoElement

    const written: number[] = []
    let time = 10
    Object.defineProperty(video, 'currentTime', {
      configurable: true,
      get: () => time,
      set: (v: number) => {
        written.push(v)
        time = v
      },
    })

    fireEvent.timeUpdate(video)

    expect(written).toContain(2)
  })
})

describe('HLS source', () => {
  it('attaches hls.js to the video element', () => {
    const { container } = render(<MediaPlayer {...baseProps({ source: hlsSource })} />)
    const hls = FakeHls.instances[0]!
    expect(hls.loadSource).toHaveBeenCalledWith(HLS_URL)
    expect(hls.attachMedia).toHaveBeenCalledWith(container.querySelector('video'))
  })

  it('does not use hls.js for a direct source', () => {
    render(<MediaPlayer {...baseProps()} />)
    expect(FakeHls.instances).toHaveLength(0)
  })

  it('sets hls.audioTrack to the selected track position', () => {
    const { rerender } = render(
      <MediaPlayer {...baseProps({ source: hlsSource, hlsAudioStreamIndex: 0 })} />,
    )
    const hls = FakeHls.instances[0]!
    expect(hls.audioTrack).toBe(0)
    rerender(<MediaPlayer {...baseProps({ source: hlsSource, hlsAudioStreamIndex: 2 })} />)
    expect(hls.audioTrack).toBe(2)
    expect(FakeHls.instances).toHaveLength(1)
  })

  it('renders no audio element in either mode', () => {
    for (const source of [baseProps().source, hlsSource]) {
      for (const isVideo of [true, false]) {
        const { container, unmount } = render(<MediaPlayer {...baseProps({ source, isVideo })} />)
        expect(container.querySelector('audio')).toBeNull()
        expect(container.querySelector('video')).toBeTruthy()
        unmount()
      }
    }
  })

  it('destroys hls on unmount and on source change', () => {
    const { rerender, unmount } = render(<MediaPlayer {...baseProps({ source: hlsSource })} />)
    const first = FakeHls.instances[0]!
    rerender(
      <MediaPlayer
        {...baseProps({ source: { kind: 'hls', url: '/cutter/hls/other/master.m3u8' } })}
      />,
    )
    expect(first.destroy).toHaveBeenCalledTimes(1)
    const second = FakeHls.instances[1]!
    expect(second.loadSource).toHaveBeenCalledWith('/cutter/hls/other/master.m3u8')
    unmount()
    expect(second.destroy).toHaveBeenCalledTimes(1)
  })

  it('recovers from a fatal media error once, then shows the error UI', () => {
    const { container } = render(<MediaPlayer {...baseProps({ source: hlsSource })} />)
    const hls = FakeHls.instances[0]!
    const fatal = { fatal: true, type: 'mediaError', details: 'bufferStalled' }

    act(() => hls.emit('hlsError', fatal))
    expect(hls.recoverMediaError).toHaveBeenCalledTimes(1)
    expect(container.textContent).not.toMatch(/Playback failed/)

    act(() => hls.emit('hlsError', fatal))
    expect(hls.recoverMediaError).toHaveBeenCalledTimes(1)
    expect(container.textContent).toMatch(/Playback failed|preview/i)
  })

  it('shows the error UI for a fatal network error without recovering', () => {
    const { container } = render(<MediaPlayer {...baseProps({ source: hlsSource })} />)
    const hls = FakeHls.instances[0]!
    act(() => hls.emit('hlsError', { fatal: true, type: 'networkError', details: 'fragLoadError' }))
    expect(hls.recoverMediaError).not.toHaveBeenCalled()
    expect(container.textContent).toMatch(/network/i)
  })

  it('ignores non-fatal hls errors', () => {
    const { container } = render(<MediaPlayer {...baseProps({ source: hlsSource })} />)
    const hls = FakeHls.instances[0]!
    act(() => hls.emit('hlsError', { fatal: false, type: 'networkError', details: 'x' }))
    expect(container.textContent).not.toMatch(/network/i)
  })

  it('retries fragment loads long enough to ride out encoder catch-up', () => {
    render(<MediaPlayer {...baseProps({ source: hlsSource })} />)
    const config = FakeHls.instances[0]!.config as {
      fragLoadPolicy: {
        default: { maxTimeToFirstByteMs: number; errorRetry: { maxNumRetry: number } }
      }
    }
    expect(config.fragLoadPolicy.default.maxTimeToFirstByteMs).toBeGreaterThanOrEqual(60000)
    expect(config.fragLoadPolicy.default.errorRetry.maxNumRetry).toBeGreaterThanOrEqual(8)
  })
})

describe('direct playback fallback', () => {
  it('calls onDirectPlaybackFailed when the error comes before playback started', () => {
    const onFail = vi.fn()
    const { container } = render(<MediaPlayer {...baseProps({ onDirectPlaybackFailed: onFail })} />)
    fireEvent.error(container.querySelector('video') as HTMLVideoElement)
    expect(onFail).toHaveBeenCalledTimes(1)
  })

  it('does not call it once playback has started', () => {
    const onFail = vi.fn()
    const { container } = render(<MediaPlayer {...baseProps({ onDirectPlaybackFailed: onFail })} />)
    const video = container.querySelector('video') as HTMLVideoElement
    fireEvent.playing(video)
    fireEvent.error(video)
    expect(onFail).not.toHaveBeenCalled()
  })

  it('does not call it for an hls source', () => {
    const onFail = vi.fn()
    const { container } = render(
      <MediaPlayer {...baseProps({ source: hlsSource, onDirectPlaybackFailed: onFail })} />,
    )
    fireEvent.error(container.querySelector('video') as HTMLVideoElement)
    expect(onFail).not.toHaveBeenCalled()
  })
})

describe('position across a source switch of the same file', () => {
  function trackTime(video: HTMLVideoElement, start: number) {
    const state = { time: start, written: [] as number[] }
    Object.defineProperty(video, 'currentTime', {
      configurable: true,
      get: () => state.time,
      set: (v: number) => {
        state.written.push(v)
        state.time = v
      },
    })
    return state
  }

  it('keeps the position when the direct source is reloaded (remux track switch)', () => {
    const { container, rerender } = render(<MediaPlayer {...baseProps({ mediaKey: 'f1' })} />)
    const video = container.querySelector('video') as HTMLVideoElement
    const state = trackTime(video, 42)
    fireEvent.timeUpdate(video)
    rerender(
      <MediaPlayer
        {...baseProps({
          mediaKey: 'f1',
          source: { kind: 'direct', url: '/cutter/stream/demo?audio_stream=2' },
        })}
      />,
    )
    expect(state.written).toContain(42)
    expect(state.time).toBe(42)
    expect(container.textContent).toContain('00:00:42')
  })

  it('starts HLS at the current position when the same file switches to HLS', () => {
    const { container, rerender } = render(<MediaPlayer {...baseProps({ mediaKey: 'f1' })} />)
    const video = container.querySelector('video') as HTMLVideoElement
    trackTime(video, 42)
    fireEvent.timeUpdate(video)
    rerender(<MediaPlayer {...baseProps({ mediaKey: 'f1', source: hlsSource })} />)
    const hls = FakeHls.instances[0]!
    expect((hls.config as { startPosition?: number }).startPosition).toBe(42)
    expect(container.textContent).toContain('00:00:42')
  })

  it('starts another file from the beginning', () => {
    const { container, rerender } = render(<MediaPlayer {...baseProps({ mediaKey: 'f1' })} />)
    const video = container.querySelector('video') as HTMLVideoElement
    const state = trackTime(video, 42)
    fireEvent.timeUpdate(video)
    rerender(<MediaPlayer {...baseProps({ mediaKey: 'f2', source: hlsSource })} />)
    const hls = FakeHls.instances[0]!
    expect((hls.config as { startPosition?: number }).startPosition ?? -1).toBe(-1)
    expect(state.written).not.toContain(42)
  })
})

describe('slots, wide fill mode and preview badge', () => {
  const precedes = (a: Node, b: Node) =>
    Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
  const strip = (container: HTMLElement) =>
    container.querySelector('canvas')!.parentElement as HTMLElement

  it('controlsExtra renders inside the controls row', () => {
    render(<MediaPlayer {...baseProps({ controlsExtra: <span>extra</span> })} />)
    const row = screen.getByLabelText('Play').parentElement as HTMLElement
    expect(row.contains(screen.getByText('extra'))).toBe(true)
  })

  it('footer renders after the strip in wide video mode', () => {
    const { container } = render(
      <MediaPlayer {...baseProps({ wide: true, footer: <p>foot</p> })} />,
    )
    const video = container.querySelector('video') as HTMLVideoElement
    const play = screen.getByLabelText('Play')
    const foot = screen.getByText('foot')
    expect(precedes(video, strip(container))).toBe(true)
    expect(precedes(strip(container), play)).toBe(true)
    expect(precedes(play, foot)).toBe(true)
  })

  it('normal mode keeps controls before the strip', () => {
    const { container } = render(<MediaPlayer {...baseProps({ footer: <p>foot</p> })} />)
    const play = screen.getByLabelText('Play')
    expect(precedes(play, strip(container))).toBe(true)
    expect(precedes(strip(container), screen.getByText('foot'))).toBe(true)
  })

  it('wide video has no 70vh cap and a 160px minimum', () => {
    const { container } = render(<MediaPlayer {...baseProps({ wide: true })} />)
    const video = container.querySelector('video') as HTMLVideoElement
    expect(video.style.maxHeight).toBe('')
    // The stage around the video box takes the free height.
    expect(video.parentElement?.parentElement?.className).toContain('min-h-[160px]')
  })

  it('preview badge on video', () => {
    const { container } = render(
      <MediaPlayer {...baseProps({ previewBadge: 'Converted for the browser' })} />,
    )
    const badge = screen.getByText('Converted preview')
    const wrapper = (container.querySelector('video') as HTMLVideoElement).parentElement!
    expect(wrapper.contains(badge)).toBe(true)
    expect(badge.getAttribute('tabindex')).toBe('0')
    expect(badge.getAttribute('title')).toBe('Converted for the browser')
    const described = document.getElementById(badge.getAttribute('aria-describedby') ?? '')
    expect(described?.textContent).toBe('Converted for the browser')
  })

  it('preview badge in audio-only controls', () => {
    render(<MediaPlayer {...baseProps({ isVideo: false, previewBadge: 'tip' })} />)
    const row = screen.getByLabelText('Play').parentElement as HTMLElement
    expect(row.contains(screen.getByText('Converted preview'))).toBe(true)
  })

  it('no badge without previewBadge', () => {
    render(<MediaPlayer {...baseProps()} />)
    expect(screen.queryByText('Converted preview')).toBeNull()
  })

  it('in wide mode only the video flexes; strip, controls and footer keep their height', () => {
    const { container } = render(
      <MediaPlayer {...baseProps({ wide: true, footer: <p>foot</p> })} />,
    )
    const root = container.firstElementChild as HTMLElement
    const stage = (container.querySelector('video') as HTMLVideoElement).parentElement!
      .parentElement!
    for (const child of Array.from(root.children)) {
      if (child === stage) continue
      expect(child.className).toContain('shrink-0')
    }
  })

  it('wide video box follows the video aspect ratio, so no black bars', () => {
    const { container } = render(
      <MediaPlayer {...baseProps({ wide: true, videoWidth: 1920, videoHeight: 800 })} />,
    )
    const video = container.querySelector('video') as HTMLVideoElement
    const box = video.parentElement!
    const stage = box.parentElement!
    expect(video.getAttribute('style')).toContain('aspect-ratio: 1920 / 800')
    expect(Number(box.style.getPropertyValue('--ar'))).toBeCloseTo(2.4)
    expect(box.className).toContain('w-[min(100cqw,calc(100cqh*var(--ar)))]')
    expect(stage.className).toContain('[container-type:size]')
  })
})

describe('MediaPlayer native HLS (Safari)', () => {
  function withNativeHls<T>(fn: () => T): T {
    FakeHls.supported = false
    const spy = vi
      .spyOn(HTMLMediaElement.prototype, 'canPlayType')
      .mockImplementation((type: string) =>
        type === 'application/vnd.apple.mpegurl' ? 'maybe' : '',
      )
    try {
      return fn()
    } finally {
      spy.mockRestore()
    }
  }

  it('keeps the direct src when switching from native HLS to a direct file', () => {
    withNativeHls(() => {
      const { container, rerender } = render(
        <MediaPlayer {...baseProps({ source: hlsSource })} />,
      )
      const video = container.querySelector('video') as HTMLVideoElement
      expect(video.getAttribute('src')).toBe(HLS_URL)
      rerender(<MediaPlayer {...baseProps({ source: { kind: 'direct', url: '/cutter/stream/next' } })} />)
      expect(video.getAttribute('src')).toBe('/cutter/stream/next')
    })
  })

  it('switches the audio track through the element in native HLS', () => {
    withNativeHls(() => {
      const tracks = Object.assign(new EventTarget(), {
        0: { enabled: true },
        1: { enabled: false },
        2: { enabled: false },
        length: 3,
      })
      Object.defineProperty(HTMLMediaElement.prototype, 'audioTracks', {
        configurable: true,
        get: () => tracks,
      })
      try {
        render(<MediaPlayer {...baseProps({ source: hlsSource, hlsAudioStreamIndex: 1 })} />)
        expect([tracks[0].enabled, tracks[1].enabled, tracks[2].enabled]).toEqual([
          false,
          true,
          false,
        ])
        // Tracks that appear later (after the playlist loads) are set too.
        tracks[1].enabled = false
        tracks[0].enabled = true
        act(() => {
          tracks.dispatchEvent(new Event('addtrack'))
        })
        expect(tracks[1].enabled).toBe(true)
        expect(tracks[0].enabled).toBe(false)
      } finally {
        delete (HTMLMediaElement.prototype as unknown as Record<string, unknown>).audioTracks
      }
    })
  })
})

describe('MediaPlayer direct video without a decodable picture', () => {
  function loadWithVideoWidth(width: number, isVideo = true) {
    const onDirectPlaybackFailed = vi.fn()
    const { container } = render(
      <MediaPlayer {...baseProps({ isVideo, onDirectPlaybackFailed })} />,
    )
    const media = container.querySelector(isVideo ? 'video' : 'audio') as HTMLMediaElement
    Object.defineProperty(media, 'videoWidth', { configurable: true, value: width })
    Object.defineProperty(media, 'videoHeight', { configurable: true, value: width ? 1080 : 0 })
    fireEvent.loadedMetadata(media)
    return onDirectPlaybackFailed
  }

  it('falls back to the converted preview when the video track has no picture', () => {
    expect(loadWithVideoWidth(0)).toHaveBeenCalledTimes(1)
  })

  it('stays on direct play when the picture decodes', () => {
    expect(loadWithVideoWidth(1920)).not.toHaveBeenCalled()
  })
})
