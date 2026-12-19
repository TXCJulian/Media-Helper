import { useEffect, useRef, useState } from 'react'
import { ChevronDownIcon } from '@/components/ui/icons'

interface Option {
  label: string
  value: string
}

type SelectColor = 'blue' | 'indigo' | 'rose' | 'emerald' | 'cyan'

interface StyledSelectProps {
  label: string
  options: Option[]
  value: string
  onChange: (value: string) => void
  color?: SelectColor
}

const focusClasses: Record<SelectColor, string> = {
  blue: 'border-[var(--accent)] shadow-[0_0_0_3px_var(--accent-glow)]',
  indigo: 'border-[var(--accent-2)] shadow-[0_0_0_3px_var(--accent-2-glow)]',
  rose: 'border-[var(--accent-3)] shadow-[0_0_0_3px_var(--accent-3-glow)]',
  emerald: 'border-[var(--accent-4)] shadow-[0_0_0_3px_var(--accent-4-glow)]',
  cyan: 'border-[var(--accent-6)] shadow-[0_0_0_3px_var(--accent-6-glow)]',
}

const selectedTextClasses: Record<SelectColor, string> = {
  blue: 'text-[var(--accent)]',
  indigo: 'text-[var(--accent-2)]',
  rose: 'text-[var(--accent-3)]',
  emerald: 'text-[var(--accent-4)]',
  cyan: 'text-[var(--accent-6)]',
}

export default function StyledSelect({
  label,
  options,
  value,
  onChange,
  color = 'blue',
}: StyledSelectProps) {
  const FOCUS_CLASS = focusClasses[color]
  const [isOpen, setIsOpen] = useState(false)
  const [focusedIndex, setFocusedIndex] = useState(-1)
  const containerRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const listRef = useRef<HTMLDivElement>(null)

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

  const selectedLabel = options.find((o) => o.value === value)?.label ?? value

  const handleSelect = (opt: Option) => {
    onChange(opt.value)
    setIsOpen(false)
    triggerRef.current?.focus()
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    switch (e.key) {
      case 'Enter':
      case ' ':
        e.preventDefault()
        if (isOpen && focusedIndex >= 0 && options[focusedIndex]) {
          handleSelect(options[focusedIndex]!)
        } else {
          setIsOpen(!isOpen)
          if (!isOpen) {
            const idx = options.findIndex((o) => o.value === value)
            setFocusedIndex(idx >= 0 ? idx : 0)
          }
        }
        break
      case 'ArrowDown':
        e.preventDefault()
        if (!isOpen) {
          setIsOpen(true)
          const idx = options.findIndex((o) => o.value === value)
          setFocusedIndex(idx >= 0 ? idx : 0)
        } else {
          setFocusedIndex((prev) => Math.min(prev + 1, options.length - 1))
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

  return (
    <div>
      <label className="field-label">{label}</label>
      <div ref={containerRef} className="relative">
        <button
          ref={triggerRef}
          type="button"
          aria-haspopup="listbox"
          aria-expanded={isOpen}
          onClick={() => {
            setIsOpen(!isOpen)
            if (!isOpen) {
              const idx = options.findIndex((o) => o.value === value)
              setFocusedIndex(idx >= 0 ? idx : 0)
            }
          }}
          onKeyDown={handleKeyDown}
          className={`flex h-10 w-full cursor-pointer items-center rounded-lg border bg-[var(--bg-input)] pr-9 pl-3 text-left font-[Geist,sans-serif] text-sm outline-none transition-colors duration-150 ${
            isOpen
              ? `bg-[var(--bg-input-focus)] ${FOCUS_CLASS}`
              : 'border-[var(--border)] hover:border-[var(--glass-border-hover)]'
          }`}
        >
          <span className="min-w-0 flex-1 truncate text-[var(--text-primary)]">
            {selectedLabel}
          </span>
          <span
            className={`pointer-events-none absolute right-3 flex text-[var(--text-tertiary)] transition-transform duration-150 ${isOpen ? 'rotate-180' : ''}`}
          >
            <ChevronDownIcon size={16} />
          </span>
        </button>

        {isOpen && (
          <div
            ref={listRef}
            className="absolute z-50 mt-2 max-h-[240px] w-full overflow-y-auto rounded-lg border border-[var(--glass-border)] bg-[var(--bg-raised)] p-1 shadow-[0_8px_24px_rgba(0,0,0,0.4)]"
            role="listbox"
          >
            {options.map((opt, i) => {
              const isSelected = opt.value === value
              const isFocused = i === focusedIndex
              return (
                <div
                  key={opt.value}
                  role="option"
                  aria-selected={isSelected}
                  onClick={() => handleSelect(opt)}
                  onMouseEnter={() => setFocusedIndex(i)}
                  className={`cursor-pointer rounded-lg px-3 py-2 text-[13px] transition-colors duration-100 ${
                    isSelected
                      ? `font-medium ${selectedTextClasses[color]}`
                      : 'text-[var(--text-primary)]'
                  } ${isFocused ? 'bg-[var(--bg-glass-hover)]' : ''}`}
                >
                  {opt.label}
                </div>
              )
            })}
          </div>
        )}
      </div>
    </div>
  )
}
