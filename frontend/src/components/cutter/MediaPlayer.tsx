import { useRef, useState, useEffect, useCallback, useId } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import Hls from 'hls.js'
import WaveformBar from '@/components/cutter/WaveformBar'
import ThumbnailStrip from '@/components/cutter/ThumbnailStrip'

export type PlayerSource = { kind: 'direct'; url: string } | { kind: 'hls'; url: string }

interface MediaPlayerProps {
  source: PlayerSource
  /**
   * Identifies the file behind `source`. When the source changes but the key
   * stays (a remux reload for an audio track, a switch to HLS), playback
   * resumes at the current position instead of 0.
   */
  mediaKey?: string
  /** Position of the selected audio track in the HLS master (= position in probe.audio_streams). */
  hlsAudioStreamIndex: number | null
  /** Called when a direct source errors before playback started; the parent switches to HLS. */
  onDirectPlaybackFailed: () => void
  isVideo: boolean
  peaks: number[]
  duration: number
  sourceAspectRatio?: string | null
  videoWidth?: number | null
  videoHeight?: number | null
  inPoint: number
  outPoint: number
  onInPointChange: (time: number) => void
  onOutPointChange: (time: number) => void
  thumbnailUrl?: string
  /**
   * Wide layout: the player fills its parent's height (flex column). The video
   * takes the free space; strip, controls and footer keep their natural size.
   */
  wide?: boolean
  /** Rendered at the end of the controls row. */
  controlsExtra?: ReactNode
  /** Rendered last, below the player. */
  footer?: ReactNode
  /** When set, a focusable "Converted preview" badge shows this text as its tooltip. */
  previewBadge?: string
}

// After a seek the backend may answer a segment request with 503 + Retry-After
// (or hold it) while ffmpeg catches up. hls.js ignores Retry-After, so give the
// first byte up to 90 s and retry errors for ~40 s instead of the defaults
// (10 s / 6 retries) so a slow restart is not reported as a fatal error.
const HLS_CONFIG = {
  fragLoadPolicy: {
    default: {
      maxTimeToFirstByteMs: 90_000,
      maxLoadTimeMs: 120_000,
      timeoutRetry: { maxNumRetry: 4, retryDelayMs: 0, maxRetryDelayMs: 0 },
      errorRetry: { maxNumRetry: 12, retryDelayMs: 1000, maxRetryDelayMs: 4000 },
    },
  },
}

/** "1920 / 800" → 2.4; falls back to 16:9 for anything unparsable. */
function aspectNumber(ratio: string): number {
  const [w, h] = ratio.split('/').map((part) => parseFloat(part))
  return w && h && w > 0 && h > 0 ? w / h : 16 / 9
}

function formatTime(seconds: number): string {
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  const s = Math.floor(seconds % 60)
  return [h, m, s].map((v) => String(v).padStart(2, '0')).join(':')
}

const MEDIA_ERROR_CODE_LABELS = ['', 'ABORTED', 'NETWORK', 'DECODE', 'SRC_NOT_SUPPORTED']

const MEDIA_ERROR_HINTS: Array<{ match: RegExp; hint: string }> = [
  {
    match: /DEMUXER_ERROR_NO_SUPPORTED_STREAMS|no supported streams/i,
    hint: 'This file likely uses a video or audio codec your browser cannot decode.',
  },
  {
    match: /SRC_NOT_SUPPORTED|NotSupportedError/i,
    hint: 'The browser cannot play this media source directly.',
  },
  {
    match: /DECODE|decode|corrupt|invalid data/i,
    hint: 'The media stream could not be decoded. The file may be damaged or use an unsupported codec profile.',
  },
  {
    match: /NETWORK|ERR_|Failed to fetch/i,
    hint: 'The stream could not be loaded due to a network or server issue. Retry in a moment.',
  },
]

function getFriendlyMediaError(technical: string, code: number): string {
  for (const entry of MEDIA_ERROR_HINTS) {
    if (entry.match.test(technical)) return entry.hint
  }

  if (code === 4) {
    return 'This media format is not supported by your browser.'
  }
  if (code === 3) {
    return 'The browser could not decode the media stream. The codec or profile may not be supported.'
  }
  if (code === 2) {
    return 'A network error interrupted media playback. Please retry.'
  }
  if (code === 1) {
    return 'Playback was aborted before the stream became ready.'
  }

  return 'Playback failed for this media source.'
}

type NativeAudioTracks = EventTarget & { length: number; [index: number]: { enabled: boolean } }

export default function MediaPlayer({
  source,
  mediaKey,
  hlsAudioStreamIndex,
  onDirectPlaybackFailed,
  isVideo,
  peaks,
  duration,
  sourceAspectRatio,
  videoWidth,
  videoHeight,
  inPoint,
  outPoint,
  onInPointChange,
  onOutPointChange,
  thumbnailUrl,
  wide = false,
  controlsExtra,
  footer,
  previewBadge,
}: MediaPlayerProps) {
  const END_TOLERANCE_SECONDS = 0.05
  // Audio-only sources also play in a (hidden) <video>: hls.js needs a video element.
  const mediaRef = useRef<HTMLVideoElement | null>(null)
  const hlsRef = useRef<Hls | null>(null)
  const playbackStartedRef = useRef(false)
  const onDirectFailedRef = useRef(onDirectPlaybackFailed)
  onDirectFailedRef.current = onDirectPlaybackFailed
  const volumeControlRef = useRef<HTMLDivElement | null>(null)
  const rafRef = useRef<number>(0)
  const inPointRef = useRef(inPoint)
  const outPointRef = useRef(outPoint)
  const [currentTime, setCurrentTime] = useState(0)
  // Position as of the render that changed the source: the element itself is
  // already reset to 0 by then (React sets the new src before effects run).
  const positionRef = useRef(0)
  positionRef.current = currentTime
  const mediaKeyRef = useRef<string | undefined>(undefined)
  const [isPlaying, setIsPlaying] = useState(false)
  const [volume, setVolume] = useState(() => {
    const saved = localStorage.getItem('cutter-volume')
    return saved != null ? parseFloat(saved) : 1
  })
  const [muted, setMuted] = useState(false)
  const [loadedAspectRatio, setLoadedAspectRatio] = useState<string | null>(null)
  const fallbackAspectRatio =
    sourceAspectRatio && sourceAspectRatio.trim().length > 0
      ? sourceAspectRatio
      : videoWidth != null && videoHeight != null && videoWidth > 0 && videoHeight > 0
        ? `${videoWidth} / ${videoHeight}`
        : '16 / 9'
  const videoAspectRatio = loadedAspectRatio ?? fallbackAspectRatio

  useEffect(() => {
    inPointRef.current = inPoint
    outPointRef.current = outPoint
  }, [inPoint, outPoint])

  const enforceTrimBounds = useCallback((el: HTMLVideoElement): boolean => {
    const start = inPointRef.current
    const end = outPointRef.current

    // A job saved without cut settings reopens with outPoint 0, and the probe
    // that supplies the real duration lands a moment later. Until it does, the
    // comparison below is true at every position, so each timeupdate seeks back
    // to the in point — and on a preload="none" element with nothing buffered
    // every seek issues a fresh range request, flooding the server.
    if (!(end > start)) return false

    if (el.currentTime >= end - END_TOLERANCE_SECONDS) {
      el.currentTime = start
      setCurrentTime(start)
      return true
    }

    return false
  }, [])

  // ── Cut-preview RAF loop ──────────────────────────────────────
  const startLoop = useCallback(() => {
    if (rafRef.current) return

    const tick = () => {
      const el = mediaRef.current
      if (!el) return
      if (el.paused) {
        rafRef.current = 0
        return
      }
      enforceTrimBounds(el)
      setCurrentTime(el.currentTime)
      rafRef.current = requestAnimationFrame(tick)
    }
    rafRef.current = requestAnimationFrame(tick)
  }, [enforceTrimBounds])

  const stopLoop = useCallback(() => {
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current)
      rafRef.current = 0
    }
  }, [])

  // Clean up RAF on unmount
  useEffect(() => stopLoop, [stopLoop])

  // Sync volume to the media element
  useEffect(() => {
    if (mediaRef.current) {
      mediaRef.current.muted = false
      mediaRef.current.volume = muted ? 0 : volume
    }
  }, [volume, muted])

  // Persist volume to localStorage
  useEffect(() => {
    localStorage.setItem('cutter-volume', String(volume))
  }, [volume])

  const adjustVolumeByWheel = useCallback((deltaY: number) => {
    const delta = deltaY < 0 ? 0.1 : -0.1
    setVolume((v) => {
      const next = Math.max(0, Math.min(1, v + delta))
      if (next > 0) setMuted(false)
      return next
    })
  }, [])

  // Use a non-passive native listener so wheel changes volume without page scroll.
  useEffect(() => {
    const el = volumeControlRef.current
    if (!el) return

    const onWheel = (event: WheelEvent) => {
      event.preventDefault()
      event.stopPropagation()
      adjustVolumeByWheel(event.deltaY)
    }

    el.addEventListener('wheel', onWheel, { passive: false })
    return () => {
      el.removeEventListener('wheel', onWheel)
    }
  }, [adjustVolumeByWheel])

  // Reset state and (re)attach the source whenever it changes. Direct sources
  // use the element's src; HLS sources go through hls.js (or the browser's
  // native HLS, e.g. Safari). The instance is destroyed on change and unmount.
  useEffect(() => {
    setMediaError('')
    setLoadedAspectRatio(null)
    playbackStartedRef.current = false
    const sameMedia = mediaKey !== undefined && mediaKeyRef.current === mediaKey
    mediaKeyRef.current = mediaKey
    const resumeAt = sameMedia ? positionRef.current : 0
    const el = mediaRef.current
    if (el) {
      el.pause()
      setIsPlaying(false)
      stopLoop()
    }
    if (source.kind === 'direct') {
      if (el) {
        el.load()
        // Before metadata this sets the default playback start position.
        if (resumeAt > 0) el.currentTime = resumeAt
        setCurrentTime(resumeAt)
      }
      return
    }
    if (!el) return
    setCurrentTime(resumeAt)
    if (Hls.isSupported()) {
      const hls = new Hls(resumeAt > 0 ? { ...HLS_CONFIG, startPosition: resumeAt } : HLS_CONFIG)
      hlsRef.current = hls
      let recovered = false
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data.fatal) return
        if (data.type === Hls.ErrorTypes.MEDIA_ERROR && !recovered) {
          recovered = true
          hls.recoverMediaError()
          return
        }
        const technical = data.details ?? data.type
        const friendly =
          data.type === Hls.ErrorTypes.NETWORK_ERROR
            ? 'The preview stream could not be loaded due to a network or server issue. Retry in a moment.'
            : 'The preview stream could not be played.'
        setMediaError(`${friendly}\nPreview error: ${technical}`)
        setIsPlaying(false)
        stopLoop()
        console.error('[MediaPlayer]', 'hls', technical, 'src:', source.url)
      })
      hls.loadSource(source.url)
      hls.attachMedia(el)
      return () => {
        hls.destroy()
        if (hlsRef.current === hls) hlsRef.current = null
      }
    }
    if (el.canPlayType('application/vnd.apple.mpegurl')) {
      el.src = source.url
      el.load()
      if (resumeAt > 0) el.currentTime = resumeAt
      return () => {
        // On a switch to a direct file React has already set the new src by
        // the time this runs; only clear what this effect set.
        if (el.getAttribute('src') !== source.url) return
        el.removeAttribute('src')
        el.load()
      }
    }
    setMediaError('This browser cannot play the converted preview (no HLS support).')
  }, [source.kind, source.url, mediaKey, stopLoop])

  // Switch the HLS audio rendition; renditions follow probe.audio_streams order.
  useEffect(() => {
    if (hlsAudioStreamIndex == null || source.kind !== 'hls') return
    const hls = hlsRef.current
    if (!hls) {
      // Native HLS (Safari): the element lists the renditions itself.
      // AudioTrackList is Safari-only and missing from TypeScript's DOM types.
      const tracks = (
        mediaRef.current as (HTMLMediaElement & { audioTracks?: NativeAudioTracks }) | null
      )?.audioTracks
      if (!tracks) return
      const applyNative = () => {
        for (let i = 0; i < tracks.length; i++) {
          const track = tracks[i]
          const enabled = i === hlsAudioStreamIndex
          if (track && track.enabled !== enabled) track.enabled = enabled
        }
      }
      applyNative()
      tracks.addEventListener('addtrack', applyNative)
      return () => {
        tracks.removeEventListener('addtrack', applyNative)
      }
    }
    const apply = () => {
      if (hls.audioTrack !== hlsAudioStreamIndex) hls.audioTrack = hlsAudioStreamIndex
    }
    apply()
    hls.on(Hls.Events.AUDIO_TRACKS_UPDATED, apply)
    return () => {
      hls.off(Hls.Events.AUDIO_TRACKS_UPDATED, apply)
    }
  }, [hlsAudioStreamIndex, source.kind, source.url])

  // ── Play / Pause toggle ───────────────────────────────────────
  const togglePlay = useCallback(() => {
    const el = mediaRef.current
    if (!el) return

    if (isPlaying) {
      el.pause()
      setIsPlaying(false)
      stopLoop()
    } else {
      // Only reset to inPoint if outside trim range or playback finished
      if (
        el.currentTime < inPoint ||
        el.currentTime >= outPoint - END_TOLERANCE_SECONDS ||
        el.ended
      ) {
        el.currentTime = inPoint
        setCurrentTime(inPoint)
      }
      const playPromise = el.play()
      if (playPromise && typeof playPromise.then === 'function') {
        playPromise
          .then(() => {
            setIsPlaying(true)
            startLoop()
          })
          .catch(() => {
            setIsPlaying(false)
            stopLoop()
          })
      } else {
        setIsPlaying(true)
        startLoop()
      }
    }
  }, [isPlaying, inPoint, outPoint, startLoop, stopLoop])

  // ── Always seek to inPoint when it changes ──────────────────
  useEffect(() => {
    const el = mediaRef.current
    if (!el) return
    el.currentTime = inPoint
    setCurrentTime(inPoint)
  }, [inPoint])

  // ── Sync when media ends or pauses externally ─────────────────
  const handlePause = useCallback(() => {
    setIsPlaying(false)
    stopLoop()
  }, [stopLoop])

  const handleTimeUpdate = useCallback(() => {
    const el = mediaRef.current
    if (!el) return
    enforceTrimBounds(el)
    // While playing, RAF already updates currentTime at frame rate.
    if (!isPlaying) {
      setCurrentTime(el.currentTime)
    }
  }, [enforceTrimBounds, isPlaying])

  const handleLoadedMetadata = useCallback(() => {
    const el = mediaRef.current
    if (!(el instanceof HTMLVideoElement)) return
    if (el.videoWidth > 0 && el.videoHeight > 0) {
      setLoadedAspectRatio(`${el.videoWidth} / ${el.videoHeight}`)
    } else if (isVideo && source.kind === 'direct' && !playbackStartedRef.current) {
      // The browser can read the file but not decode its video (HEVC without
      // hardware support, Firefox): it would play sound over a black picture
      // and raise no error. Use the converted preview instead.
      console.warn('[MediaPlayer]', 'no decodable video track, src:', source.url)
      onDirectFailedRef.current()
    }
  }, [isVideo, source.kind, source.url])

  const handleEnded = useCallback(() => {
    const el = mediaRef.current
    if (!el) return

    const start = inPointRef.current
    el.currentTime = start
    setCurrentTime(start)

    const playPromise = el.play()
    if (playPromise && typeof playPromise.then === 'function') {
      playPromise
        .then(() => {
          setIsPlaying(true)
          startLoop()
        })
        .catch(() => {
          setIsPlaying(false)
          stopLoop()
        })
    } else {
      setIsPlaying(true)
      startLoop()
    }
  }, [startLoop, stopLoop])

  const [mediaError, setMediaError] = useState<string>('')

  const handleMediaError = useCallback(() => {
    const el = mediaRef.current
    if (!el) return
    const err = el.error
    const msg = err
      ? (() => {
          const technical = err.message || MEDIA_ERROR_CODE_LABELS[err.code] || 'unknown'
          const friendly = getFriendlyMediaError(technical, err.code)
          return `${friendly}\nMedia error ${err.code}: ${technical}`
        })()
      : 'Playback failed for an unknown reason.'
    // HLS errors are reported through hls.js; the element's own error only
    // matters for direct playback (and native HLS).
    if (hlsRef.current) return
    setMediaError(msg)
    setIsPlaying(false)
    stopLoop()
    console.error('[MediaPlayer]', msg, 'src:', source.url)
    if (source.kind === 'direct' && !playbackStartedRef.current) {
      onDirectFailedRef.current()
    }
  }, [source.kind, source.url, stopLoop])

  // ── Seek from WaveformBar ─────────────────────────────────────
  const handleSeek = useCallback((time: number) => {
    const el = mediaRef.current
    if (!el) return
    el.currentTime = time
    setCurrentTime(time)
  }, [])

  // ── Preview badge ─────────────────────────────────────────────
  const badgeTipId = useId()
  const badge = previewBadge ? (
    <>
      <span
        tabIndex={0}
        title={previewBadge}
        aria-describedby={badgeTipId}
        className={`shrink-0 rounded-md border border-amber-400/40 bg-amber-500/15 px-2 py-0.5 text-[12px] font-medium text-amber-200 outline-none focus-visible:ring-2 focus-visible:ring-amber-300/60 ${
          isVideo ? 'absolute top-2 left-2 z-10 backdrop-blur-sm' : ''
        }`}
      >
        Converted preview
      </span>
      <span id={badgeTipId} className="sr-only">
        {previewBadge}
      </span>
    </>
  ) : null

  // ── Controls bar ──────────────────────────────────────────────
  const controls = (
    <div key="controls" className="flex shrink-0 items-center gap-3 px-1 py-2">
      {!isVideo && badge}
      <button
        type="button"
        onClick={togglePlay}
        className="flex h-9 w-9 items-center justify-center rounded-lg
                   border border-[var(--glass-border)] bg-[var(--bg-glass)]
                   text-sm text-white/80 backdrop-blur-sm transition-colors
                   hover:border-emerald-400/40 hover:text-emerald-300"
        aria-label={isPlaying ? 'Pause' : 'Play'}
      >
        {isPlaying ? '\u23F8' : '\u25B6'}
      </button>
      <span className="font-mono text-xs text-white/60">
        {formatTime(currentTime)} / {formatTime(duration)}
      </span>
      <div ref={volumeControlRef} className="ml-auto flex items-center gap-1.5">
        <button
          type="button"
          onClick={() => setMuted((m) => !m)}
          className="flex h-9 w-9 items-center justify-center rounded-lg text-white/60 transition-colors hover:text-white/90"
          aria-label={muted ? 'Unmute' : 'Mute'}
        >
          {muted || volume === 0 ? (
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M11 5L6 9H2v6h4l5 4V5z" />
              <line x1="23" y1="9" x2="17" y2="15" />
              <line x1="17" y1="9" x2="23" y2="15" />
            </svg>
          ) : volume < 0.5 ? (
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M11 5L6 9H2v6h4l5 4V5z" />
              <path d="M15.54 8.46a5 5 0 010 7.07" />
            </svg>
          ) : (
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M11 5L6 9H2v6h4l5 4V5z" />
              <path d="M15.54 8.46a5 5 0 010 7.07" />
              <path d="M19.07 4.93a10 10 0 010 14.14" />
            </svg>
          )}
        </button>
        <input
          type="range"
          min={0}
          max={1}
          step={0.01}
          value={muted ? 0 : volume}
          onChange={(e) => {
            const v = parseFloat(e.target.value)
            setVolume(v)
            if (v > 0) setMuted(false)
          }}
          className="h-1 w-16 cursor-pointer appearance-none rounded-full bg-white/10
                     [&::-webkit-slider-thumb]:h-3 [&::-webkit-slider-thumb]:w-3
                     [&::-webkit-slider-thumb]:appearance-none [&::-webkit-slider-thumb]:rounded-full
                     [&::-webkit-slider-thumb]:bg-emerald-400"
          aria-label="Volume"
        />
      </div>
      {controlsExtra}
    </div>
  )

  // ── Strip (thumbnails or waveform) ────────────────────────────
  const strip = thumbnailUrl ? (
    <ThumbnailStrip
      key="strip"
      thumbnailUrl={thumbnailUrl}
      duration={duration}
      inPoint={inPoint}
      outPoint={outPoint}
      currentTime={currentTime}
      onInPointChange={onInPointChange}
      onOutPointChange={onOutPointChange}
      onSeek={handleSeek}
    />
  ) : (
    <WaveformBar
      key="strip"
      peaks={peaks}
      duration={duration}
      inPoint={inPoint}
      outPoint={outPoint}
      currentTime={currentTime}
      onInPointChange={onInPointChange}
      onOutPointChange={onOutPointChange}
      onSeek={handleSeek}
      size={isVideo ? 'small' : wide ? 'fill' : 'large'}
    />
  )

  const errorBox = mediaError && (
    <div className="shrink-0 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs whitespace-pre-line text-red-300">
      {mediaError}
    </div>
  )

  // Only the video flexes; an overflow-hidden strip would otherwise shrink to nothing.
  const stripSlot = (
    <div key="strip" className="shrink-0">
      {strip}
    </div>
  )
  const footerSlot = footer ? <div className="shrink-0">{footer}</div> : null

  const rootClass = wide ? 'flex min-h-0 flex-1 flex-col gap-2' : 'flex flex-col gap-2'

  // ── Video mode ────────────────────────────────────────────────
  if (isVideo) {
    return (
      <div className={rootClass}>
        {/* Wide: the stage takes the free height; the box inside is as large as fits
            while keeping the video's own ratio, so the picture gets no black bars. */}
        <div
          className={
            wide
              ? 'flex min-h-[160px] flex-1 items-center justify-center [container-type:size]'
              : 'contents'
          }
        >
          {/* Hardware-decoded frames are padded to 16-row blocks; at fractional
              heights Chrome can blend those garbage rows into the bottom line.
              The video hangs 3px below this clipping wrapper to hide it. */}
          <div
            className={`relative flex justify-center overflow-hidden rounded-xl bg-black ${
              wide ? 'w-[min(100cqw,calc(100cqh*var(--ar)))]' : ''
            }`}
            style={wide ? ({ '--ar': aspectNumber(videoAspectRatio) } as CSSProperties) : undefined}
          >
            {badge}
            <video
              ref={mediaRef}
              src={source.kind === 'direct' ? source.url : undefined}
              className="-mb-[3px] w-full cursor-pointer rounded-xl bg-black"
              style={{ aspectRatio: videoAspectRatio }}
              onClick={togglePlay}
              onPause={handlePause}
              onTimeUpdate={handleTimeUpdate}
              onEnded={handleEnded}
              onLoadedMetadata={handleLoadedMetadata}
              onError={handleMediaError}
              onPlaying={() => {
                playbackStartedRef.current = true
              }}
              onCanPlay={() => setMediaError('')}
              preload="none"
              playsInline
            />
          </div>
        </div>
        {errorBox}
        {/* Keyed so toggling wide reorders them without remounting. */}
        {wide ? [stripSlot, controls] : [controls, stripSlot]}
        {footerSlot}
      </div>
    )
  }

  // ── Audio mode ────────────────────────────────────────────────
  return (
    <div className={rootClass}>
      <video
        ref={mediaRef}
        src={source.kind === 'direct' ? source.url : undefined}
        preload="none"
        playsInline
        onPause={handlePause}
        onTimeUpdate={handleTimeUpdate}
        onEnded={handleEnded}
        onError={handleMediaError}
        onPlaying={() => {
          playbackStartedRef.current = true
        }}
        onCanPlay={() => setMediaError('')}
        style={{ position: 'absolute', opacity: 0, pointerEvents: 'none', width: 0, height: 0 }}
      />
      {errorBox}
      {strip}
      {controls}
      {footerSlot}
    </div>
  )
}
