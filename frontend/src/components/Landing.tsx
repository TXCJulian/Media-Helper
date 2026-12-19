import type { CSSProperties, ReactElement, ReactNode } from 'react'
import {
  AlertIcon,
  ChevronRightIcon,
  DiscIcon,
  DownloadIcon,
  MicIcon,
  MusicIcon,
  ScissorsIcon,
  TvIcon,
} from '@/components/ui/icons'

export type PanelName = 'episodes' | 'music' | 'lyrics' | 'cutter' | 'download' | 'encoder'

interface LandingProps {
  onNavigate: (panel: PanelName) => void
  enabledFeatures: PanelName[]
  backendStatus: 'checking' | 'connected' | 'unreachable'
  onLogout?: () => void
}

/** Each tool keeps one muted hue (see --accent-* in index.css) on its icon tile. */
const cards: {
  id: PanelName
  icon: ReactNode
  title: string
  desc: string
  hue: string
}[] = [
  {
    id: 'episodes',
    icon: <TvIcon size={20} />,
    title: 'Episode renamer',
    desc: 'Match a season folder against TMDB and rename its episodes',
    hue: 'var(--accent)',
  },
  {
    id: 'music',
    icon: <MusicIcon size={20} />,
    title: 'Music renamer',
    desc: 'Rename music files from their metadata tags',
    hue: 'var(--accent-2)',
  },
  {
    id: 'download',
    icon: <DownloadIcon size={20} />,
    title: 'Downloader',
    desc: 'Download video and audio into a library folder with yt-dlp',
    hue: 'var(--accent-6)',
  },
  {
    id: 'lyrics',
    icon: <MicIcon size={20} />,
    title: 'Lyric transcriber',
    desc: 'Transcribe song lyrics with Whisper',
    hue: 'var(--accent-3)',
  },
  {
    id: 'cutter',
    icon: <ScissorsIcon size={20} />,
    title: 'Media cutter',
    desc: 'Trim audio and video on the waveform with FFmpeg',
    hue: 'var(--accent-4)',
  },
  {
    id: 'encoder',
    icon: <DiscIcon size={20} />,
    title: 'Auto encoder',
    desc: 'Encode video files with HandBrake presets',
    hue: 'var(--accent-5)',
  },
]

const STATUS_LABEL: Record<LandingProps['backendStatus'], string> = {
  checking: 'Connecting',
  connected: 'Backend connected',
  unreachable: 'Backend unreachable',
}

export default function Landing({
  onNavigate,
  enabledFeatures,
  backendStatus,
  onLogout,
}: LandingProps): ReactElement {
  const visibleCards = cards
    .filter((card) => enabledFeatures.includes(card.id))
    .sort((a, b) => enabledFeatures.indexOf(a.id) - enabledFeatures.indexOf(b.id))

  return (
    <div className="min-h-screen">
      <header className="flex h-14 items-center gap-3 border-b border-[var(--border)] px-8">
        <span className="text-base font-medium">Media Helper</span>
        <span className="ml-auto flex items-center gap-2 text-[13px] text-[var(--text-secondary)]">
          <span
            aria-hidden="true"
            className={`h-1.5 w-1.5 rounded-full ${
              backendStatus === 'connected'
                ? 'bg-[var(--success)]'
                : backendStatus === 'unreachable'
                  ? 'bg-[var(--error)]'
                  : 'bg-[var(--text-tertiary)]'
            }`}
          />
          {STATUS_LABEL[backendStatus]}
        </span>
        {onLogout && (
          <button
            type="button"
            onClick={onLogout}
            className="h-8 rounded-lg border border-[var(--glass-border)] px-3 text-[13px] text-[var(--text-secondary)] transition-colors duration-150 hover:border-[var(--glass-border-hover)] hover:text-[var(--text-primary)]"
          >
            Sign out
          </button>
        )}
      </header>

      <main className="mx-auto max-w-[1120px] px-8 pt-16 pb-24">
        <div className="mb-8">
          <h1 className="text-[28px] leading-9 font-medium">Tools</h1>
          <p className="mt-1 text-sm text-[var(--text-secondary)]">
            Rename, download, transcribe, trim and encode the files in your media library
          </p>
        </div>

        {backendStatus === 'unreachable' ? (
          <div className="flex max-w-[480px] gap-3 rounded-2xl border border-[var(--glass-border)] bg-[var(--bg-card)] p-6">
            <span className="mt-0.5 text-red-400">
              <AlertIcon size={18} />
            </span>
            <div>
              <p className="text-[15px] font-medium">Backend unreachable</p>
              <p className="mt-1 text-sm text-[var(--text-secondary)]">
                The Media Helper backend didn’t answer. Check that the server is running and
                reachable from this browser.
              </p>
            </div>
          </div>
        ) : visibleCards.length > 0 ? (
          <div className="grid animate-[panelSlideIn_400ms_var(--ease)_both] grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
            {visibleCards.map((card) => (
              <button
                key={card.id}
                type="button"
                onClick={() => onNavigate(card.id)}
                style={{ '--tc': card.hue } as CSSProperties}
                className="group relative flex min-h-[184px] flex-col items-start rounded-2xl border border-[var(--glass-border)] bg-[var(--bg-card)] p-6 text-left transition-colors duration-150 hover:border-[var(--glass-border-hover)] hover:bg-[var(--bg-raised)]"
              >
                <span className="mb-5 flex h-10 w-10 items-center justify-center rounded-[10px] border border-[color-mix(in_srgb,var(--tc)_22%,transparent)] bg-[color-mix(in_srgb,var(--tc)_12%,transparent)] text-[var(--tc)]">
                  {card.icon}
                </span>
                <span className="mb-1 text-base leading-6 font-medium">{card.title}</span>
                <span className="text-[13px] leading-5 text-[var(--text-secondary)]">
                  {card.desc}
                </span>
                <span className="absolute top-6 right-6 text-[var(--text-tertiary)] transition-colors duration-150 group-hover:text-[var(--text-primary)]">
                  <ChevronRightIcon size={16} />
                </span>
              </button>
            ))}
          </div>
        ) : null}
      </main>
    </div>
  )
}
