import { useEffect, useRef, useState } from 'react'
import type { AudioStreamInfo } from '@/types'

interface AudioTrackSelectProps {
  streams: AudioStreamInfo[]
  value: number
  onChange: (index: number) => void
  disabled?: boolean
  /** Where the list opens relative to the trigger. */
  placement?: 'down' | 'up'
}

function formatTrack(stream: AudioStreamInfo, i: number): string {
  let label = `Track ${i + 1}: ${stream.codec.toUpperCase()} ${stream.channels}ch`
  if (stream.language) label += ` (${stream.language})`
  if (stream.title) label += ` - ${stream.title}`
  return label
}

export default function AudioTrackSelect({
  streams,
  value,
  onChange,
  disabled,
  placement = 'down',
}: AudioTrackSelectProps) {
  const [isOpen, setIsOpen] = useState(false)
  const [focusedIndex, setFocusedIndex] = useState(-1)
  const containerRef = useRef<HTMLDivElement>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!isOpen) return
    const handler = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setIsOpen(false)
      }
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [isOpen])

  useEffect(() => {
    if (!isOpen || focusedIndex < 0 || !listRef.current) return
    const items = listRef.current.children
    if (items[focusedIndex]) {
      ;(items[focusedIndex] as HTMLElement).scrollIntoView({ block: 'nearest' })
    }
  }, [focusedIndex, isOpen])

  const handleSelect = (streamIndex: number) => {
    onChange(streamIndex)
    setIsOpen(false)
    triggerRef.current?.focus()
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (disabled) return
    switch (e.key) {
      case 'Enter':
      case ' ':
        e.preventDefault()
        if (isOpen && focusedIndex >= 0 && streams[focusedIndex]) {
          handleSelect(streams[focusedIndex]!.index)
        } else {
          setIsOpen(!isOpen)
          if (!isOpen) {
            const idx = streams.findIndex((s) => s.index === value)
            setFocusedIndex(idx >= 0 ? idx : 0)
          }
        }
        break
      case 'ArrowDown':
        e.preventDefault()
        if (!isOpen) {
          setIsOpen(true)
          const idx = streams.findIndex((s) => s.index === value)
          setFocusedIndex(idx >= 0 ? idx : 0)
        } else {
          setFocusedIndex((prev) => Math.min(prev + 1, streams.length - 1))
        }
        break
      case 'ArrowUp':
        e.preventDefault()
        if (isOpen) {
          setFocusedIndex((prev) => Math.max(prev - 1, 0))
        }
        break
      case 'Escape':
        e.preventDefault()
        setIsOpen(false)
        triggerRef.current?.focus()
        break
      case 'Tab':
        setIsOpen(false)
        break
    }
  }

  const selectedStream = streams.find((s) => s.index === value)
  const selectedListIndex = streams.findIndex((s) => s.index === value)
  const displayValue = selectedStream
    ? formatTrack(selectedStream, selectedListIndex)
    : 'Select audio track…'

  return (
    <div ref={containerRef} className="relative">
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="listbox"
        aria-expanded={isOpen}
        onClick={() => {
          if (!disabled) {
            setIsOpen(!isOpen)
            if (!isOpen) {
              const idx = streams.findIndex((s) => s.index === value)
              setFocusedIndex(idx >= 0 ? idx : 0)
            }
          }
        }}
        onKeyDown={handleKeyDown}
        disabled={disabled}
        className={`flex h-10 w-full cursor-pointer items-center rounded-lg border bg-[var(--bg-input)] pr-9 pl-3 text-left font-[Geist,sans-serif] text-[14px] outline-none transition-colors duration-150 ${
          disabled ? 'cursor-not-allowed opacity-50' : ''
        } ${
          isOpen
            ? 'border-[var(--accent-4)] bg-[var(--bg-input-focus)] shadow-[0_0_0_3px_var(--accent-4-glow)]'
            : 'border-[var(--border)] hover:border-[var(--glass-border-hover)]'
        }`}
      >
        <span className="min-w-0 flex-1 truncate text-[var(--text-primary)]">{displayValue}</span>
        <svg
          className={`pointer-events-none absolute right-3 h-3 w-3 text-[var(--text-secondary)] transition-transform duration-150 ${isOpen ? 'rotate-180' : ''}`}
          viewBox="0 0 16 16"
          fill="currentColor"
        >
          <path d="M8 11L3 6h10z" />
        </svg>
      </button>

      {isOpen && streams.length > 0 && (
        <div
          ref={listRef}
          className={`absolute z-50 ${placement === 'up' ? 'bottom-full mb-2' : 'mt-2'} max-h-[240px] w-full overflow-y-auto rounded-lg border border-[var(--glass-border)] bg-[var(--bg-raised)] p-1 shadow-[0_8px_24px_rgba(0,0,0,0.4)]`}
          role="listbox"
        >
          {streams.map((stream, i) => {
            const isSelected = stream.index === value
            const isFocused = i === focusedIndex
            return (
              <div
                key={stream.index}
                role="option"
                aria-selected={isSelected}
                onClick={() => handleSelect(stream.index)}
                onMouseEnter={() => setFocusedIndex(i)}
                className={`cursor-pointer truncate rounded-lg px-3 py-2 text-[13px] transition-colors duration-100 ${
                  isSelected ? 'font-medium text-[var(--accent-4)]' : 'text-[var(--text-primary)]'
                } ${isFocused ? 'bg-[var(--bg-glass-hover)]' : ''}`}
              >
                {formatTrack(stream, i)}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
