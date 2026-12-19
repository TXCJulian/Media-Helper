import { useEffect, useRef } from 'react'
import { TerminalIcon } from '@/components/ui/icons'

interface LogPanelProps {
  log: string[]
  error: string
  hasStarted: boolean
  idleMessage?: string
  /** Grow to fill a flex column instead of the default 420px-capped block. */
  fill?: boolean
  /** Sit in PanelLayout's side column: no top margin, taller body. */
  aside?: boolean
}

export default function LogPanel({
  log,
  error,
  hasStarted,
  idleMessage = 'Nothing has run yet',
  fill = false,
  aside = false,
}: LogPanelProps) {
  const bodyRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (bodyRef.current) {
      bodyRef.current.scrollTop = bodyRef.current.scrollHeight
    }
  }, [log, error])

  const text = log.length > 0 ? log.join('\n') : hasStarted ? '' : idleMessage
  const displayText = error ? `Error: ${error}` : text
  const isIdle = !error && log.length === 0 && !hasStarted

  const rootClass = fill
    ? 'glass flex min-h-[96px] flex-1 flex-col overflow-hidden'
    : aside
      ? 'glass overflow-hidden'
      : 'glass mt-6 overflow-hidden'
  const bodyClass = fill
    ? 'min-h-0 flex-1'
    : aside
      ? 'min-h-[240px] max-h-[calc(100vh-160px)]'
      : 'max-h-[420px]'

  return (
    <div className={rootClass}>
      <div className="flex h-11 items-center gap-2 border-b border-[var(--border)] px-4 text-[13px] font-medium">
        <span className="text-[var(--text-tertiary)]">
          <TerminalIcon size={16} />
        </span>
        Output
      </div>
      <div ref={bodyRef} className={`${bodyClass} overflow-auto bg-[var(--bg-deep)] px-4 py-3`}>
        <pre
          className={`font-[JetBrains_Mono,monospace] text-[12.5px] leading-5 whitespace-pre ${
            error
              ? 'text-red-300'
              : isIdle
                ? 'text-[var(--text-tertiary)]'
                : 'text-[var(--text-primary)]'
          }`}
        >
          {displayText}
        </pre>
      </div>
    </div>
  )
}
