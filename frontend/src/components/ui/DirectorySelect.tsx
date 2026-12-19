import { useEffect, useRef, useState } from 'react'
import { ChevronDownIcon, CloseIcon, RefreshIcon } from '@/components/ui/icons'
import type { DirectoryEntry } from '@/types'

interface DirectorySelectProps {
  directories: DirectoryEntry[]
  value: string
  base: string
  onChange: (value: string, base: string) => void
  onRefresh: () => void
  isLoading: boolean
  disabled?: boolean
  color?: 'blue' | 'indigo' | 'rose' | 'emerald' | 'cyan' | 'teal'
  showBaseLabel?: boolean
  /** When provided, shows a button that resets the selection back to "no directory". */
  onClear?: () => void
  ariaLabel?: string
}

const focusClasses = {
  blue: 'border-[var(--accent)] shadow-[0_0_0_3px_var(--accent-glow)]',
  indigo: 'border-[var(--accent-2)] shadow-[0_0_0_3px_var(--accent-2-glow)]',
  rose: 'border-[var(--accent-3)] shadow-[0_0_0_3px_var(--accent-3-glow)]',
  emerald: 'border-[var(--accent-4)] shadow-[0_0_0_3px_var(--accent-4-glow)]',
  cyan: 'border-[var(--accent-6)] shadow-[0_0_0_3px_var(--accent-6-glow)]',
  teal: 'border-[var(--accent-5)] shadow-[0_0_0_3px_var(--accent-5-glow)]',
}

const selectedTextClasses = {
  blue: 'text-[var(--accent-light)]',
  indigo: 'text-[var(--accent-2)]',
  rose: 'text-[var(--accent-3)]',
  emerald: 'text-[var(--accent-4)]',
  cyan: 'text-[var(--accent-6)]',
  teal: 'text-[var(--accent-5)]',
}

export default function DirectorySelect({
  directories,
  value,
  base,
  onChange,
  onRefresh,
  isLoading,
  disabled,
  color = 'blue',
  showBaseLabel,
  onClear,
  ariaLabel,
}: DirectorySelectProps) {
  const [isOpen, setIsOpen] = useState(false)
  const [focusedIndex, setFocusedIndex] = useState(-1)
  const containerRef = useRef<HTMLDivElement>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)

  // Close on outside click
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

  // Scroll focused item into view
  useEffect(() => {
    if (!isOpen || focusedIndex < 0 || !listRef.current) return
    const items = listRef.current.children
    const el = items[focusedIndex] as HTMLElement | undefined
    el?.scrollIntoView({ block: 'nearest' })
  }, [focusedIndex, isOpen])

  const findIndex = () => directories.findIndex((d) => d.path === value && d.base === base)

  const handleSelect = (dir: DirectoryEntry) => {
    onChange(dir.path, dir.base)
    setIsOpen(false)
    triggerRef.current?.focus()
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (disabled) return

    switch (e.key) {
      case 'Enter':
      case ' ':
        e.preventDefault()
        if (isOpen && focusedIndex >= 0 && directories[focusedIndex]) {
          handleSelect(directories[focusedIndex]!)
        } else {
          setIsOpen(!isOpen)
          if (!isOpen) {
            const idx = findIndex()
            setFocusedIndex(idx >= 0 ? idx : 0)
          }
        }
        break
      case 'ArrowDown':
        e.preventDefault()
        if (!isOpen) {
          setIsOpen(true)
          const idx = findIndex()
          setFocusedIndex(idx >= 0 ? idx : 0)
        } else {
          setFocusedIndex((prev) => Math.min(prev + 1, directories.length - 1))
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

  const displayValue =
    value || (directories.length > 0 ? 'Select a directory' : 'No directories found')

  return (
    <div className="flex items-end gap-2">
      <div className="mb-0 min-w-0 flex-1">
        <label className="field-label">Directory</label>
        <div ref={containerRef} className="relative">
          {/* Trigger button */}
          <button
            ref={triggerRef}
            type="button"
            aria-haspopup="listbox"
            aria-expanded={isOpen}
            aria-label={ariaLabel}
            value={value}
            onClick={() => {
              if (!disabled) {
                setIsOpen(!isOpen)
                if (!isOpen) {
                  const idx = findIndex()
                  setFocusedIndex(idx >= 0 ? idx : 0)
                }
              }
            }}
            onKeyDown={handleKeyDown}
            disabled={disabled || isLoading}
            className={`flex h-10 w-full cursor-pointer items-center rounded-lg border bg-[var(--bg-input)] pr-9 pl-3 text-left font-[Geist,sans-serif] text-sm outline-none transition-colors duration-150 ${
              disabled || isLoading ? 'cursor-not-allowed opacity-50' : ''
            } ${
              isOpen
                ? `bg-[var(--bg-input-focus)] ${focusClasses[color]}`
                : 'border-[var(--border)] hover:border-[var(--glass-border-hover)]'
            }`}
          >
            <span
              className={`min-w-0 flex-1 truncate ${value ? 'text-[var(--text-primary)]' : 'text-[var(--text-tertiary)]'}`}
            >
              {displayValue}
            </span>
            {showBaseLabel && value && base && (
              <span className="mr-1 shrink-0 pl-3 text-xs text-[var(--text-tertiary)]">{base}</span>
            )}
            {/* Caret */}
            <span
              className={`pointer-events-none absolute right-3 flex text-[var(--text-tertiary)] transition-transform duration-150 ${isOpen ? 'rotate-180' : ''}`}
            >
              <ChevronDownIcon size={16} />
            </span>
          </button>

          {/* Dropdown panel */}
          {isOpen && directories.length > 0 && (
            <div
              ref={listRef}
              className="absolute z-50 mt-2 max-h-[240px] w-full overflow-y-auto rounded-lg border border-[var(--glass-border)] bg-[var(--bg-raised)] p-1 shadow-[0_8px_24px_rgba(0,0,0,0.4)]"
              role="listbox"
            >
              {directories.map((dir, i) => {
                const isSelected = dir.path === value && dir.base === base
                const isFocused = i === focusedIndex
                return (
                  <div
                    key={`${dir.base}/${dir.path}`}
                    role="option"
                    aria-selected={isSelected}
                    onClick={() => handleSelect(dir)}
                    onMouseEnter={() => setFocusedIndex(i)}
                    className={`flex cursor-pointer items-center rounded-lg px-3 py-2 text-[13px] transition-colors duration-100 ${
                      isSelected
                        ? `${selectedTextClasses[color]} font-medium`
                        : 'text-[var(--text-primary)]'
                    } ${isFocused ? 'bg-[var(--bg-glass-hover)]' : ''}`}
                  >
                    <span className="truncate">{dir.path}</span>
                    {showBaseLabel && (
                      <span className="ml-auto shrink-0 pl-3 text-xs text-[var(--text-tertiary)]">
                        {dir.base}
                      </span>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </div>
      </div>
      <button
        type="button"
        onClick={onRefresh}
        disabled={disabled || isLoading}
        title="Refresh"
        className="flex h-10 w-10 shrink-0 cursor-pointer items-center justify-center rounded-lg border border-[var(--border)] bg-[var(--bg-input)] text-[var(--text-secondary)] transition-colors duration-150 hover:border-[var(--glass-border-hover)] hover:bg-[var(--bg-glass-hover)] hover:text-[var(--text-primary)] disabled:cursor-not-allowed disabled:opacity-50"
      >
        {isLoading ? <span className="spinner-sm" /> : <RefreshIcon size={16} />}
      </button>
      {onClear && (
        <button
          type="button"
          onClick={onClear}
          disabled={disabled || isLoading || !value}
          aria-label="Clear directory"
          title="Clear directory"
          className="flex h-10 w-10 shrink-0 cursor-pointer items-center justify-center rounded-lg border border-[var(--border)] bg-[var(--bg-input)] text-[var(--text-secondary)] transition-colors duration-150 hover:border-red-500/30 hover:text-red-400 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <CloseIcon size={16} />
        </button>
      )}
    </div>
  )
}
