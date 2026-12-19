import type { ReactNode } from 'react'
import { ArrowLeftIcon } from '@/components/ui/icons'

interface PanelLayoutProps {
  title: string
  onBack: () => void
  rightElement?: ReactNode
  maxWidth?: string
  /** Fill the viewport (100dvh) with no page scroll; content box drops its card. */
  fill?: boolean
  /**
   * Shown next to the form on wide screens (below it on narrow ones),
   * typically the tool's output log. Widens the page to fit both columns.
   */
  aside?: ReactNode
  children: ReactNode
}

export default function PanelLayout({
  title,
  onBack,
  rightElement,
  maxWidth,
  fill = false,
  aside,
  children,
}: PanelLayoutProps) {
  const width = maxWidth ?? (aside ? '1120px' : '780px')
  const content = (
    <div
      data-testid="panel-content"
      className={
        fill
          ? 'flex min-h-0 flex-1 flex-col'
          : 'glass-strong min-w-0 animate-[panelSlideIn_400ms_var(--ease)_both] p-6'
      }
    >
      {children}
    </div>
  )

  return (
    <div
      data-testid="panel-root"
      className={
        fill ? 'mx-auto flex flex-col px-6 py-4' : 'mx-auto min-h-screen px-6 pt-6 pb-16 md:px-8'
      }
      style={fill ? { height: '100dvh', overflow: 'hidden' } : { maxWidth: width }}
    >
      <div className={`flex shrink-0 items-center gap-3 ${fill ? 'mb-4' : 'mb-6'}`}>
        <button
          type="button"
          onClick={onBack}
          aria-label="Back to tools"
          title="Back to tools"
          className="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--glass-border)] text-[var(--text-secondary)] transition-colors duration-150 hover:bg-[var(--bg-glass-hover)] hover:text-[var(--text-primary)]"
        >
          <ArrowLeftIcon size={16} />
        </button>
        <h2 className="text-xl leading-7 font-medium">{title}</h2>
        {rightElement}
      </div>

      {aside ? (
        <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,480px)_minmax(0,1fr)]">
          {content}
          <div className="min-w-0 lg:sticky lg:top-6">{aside}</div>
        </div>
      ) : (
        content
      )}
    </div>
  )
}
