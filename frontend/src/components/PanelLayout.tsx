import type { ReactNode } from 'react'

interface PanelLayoutProps {
  title: string
  onBack: () => void
  rightElement?: ReactNode
  maxWidth?: string
  /** Fill the viewport (100dvh) with no page scroll; content box drops its glass card. */
  fill?: boolean
  children: ReactNode
}

export default function PanelLayout({
  title,
  onBack,
  rightElement,
  maxWidth = '780px',
  fill = false,
  children,
}: PanelLayoutProps) {
  return (
    <div
      data-testid="panel-root"
      className={
        fill
          ? 'relative z-1 mx-auto flex flex-col px-6 py-4'
          : 'relative z-1 mx-auto min-h-screen px-6 py-8'
      }
      style={fill ? { height: '100dvh', overflow: 'hidden' } : { maxWidth }}
    >
      <div className={`flex shrink-0 items-center gap-4 ${fill ? 'mb-4' : 'mb-7'}`}>
        <button
          type="button"
          onClick={onBack}
          className="flex h-[38px] w-[38px] cursor-pointer items-center justify-center rounded-[10px] border border-[var(--glass-border)] bg-[var(--bg-glass)] text-base text-[var(--text-secondary)] backdrop-blur-[16px] transition-all duration-200 hover:border-[var(--glass-border-hover)] hover:bg-[var(--bg-glass-hover)] hover:text-[var(--text-primary)]"
        >
          ←
        </button>
        <h2 className="text-[1.35rem] font-semibold tracking-[-0.02em]">{title}</h2>
        {rightElement}
      </div>

      <div
        data-testid="panel-content"
        className={
          fill
            ? 'flex min-h-0 flex-1 flex-col'
            : 'glass-strong stagger animate-[panelSlideIn_0.45s_cubic-bezier(0.4,0,0.2,1)] p-8'
        }
      >
        {children}
      </div>
    </div>
  )
}
