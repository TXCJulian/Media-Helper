interface SegmentedControlProps {
  options: { label: string; value: string }[]
  value: string
  onChange: (value: string) => void
  disabled?: boolean
  /** Values that are incompatible with the current state of another field.
   *  They remain clickable (auto-correction fixes the other field) but are
   *  visually dimmed so the user knows the pairing will trigger a change. */
  incompatible?: Set<string>
  /** Values that can't be selected at all right now (e.g. don't fit in
   *  available VRAM), mapped to a tooltip explaining why. Unlike
   *  `incompatible`, there's no other field whose change would fix it, so
   *  these are hard-disabled rather than dimmed. */
  unavailable?: Map<string, string>
}

const ACTIVE =
  'bg-[var(--bg-raised)] text-[var(--text-primary)] shadow-[inset_0_1px_0_rgba(255,255,255,0.08),0_0_0_1px_var(--glass-border)]'

export default function SegmentedControl({
  options,
  value,
  onChange,
  disabled,
  incompatible,
  unavailable,
}: SegmentedControlProps) {
  return (
    <div
      className="inline-flex gap-[2px] rounded-lg border border-[var(--border)] bg-[var(--bg-deep)] p-[2px]"
      role="radiogroup"
    >
      {options.map((opt) => {
        const isActive = value === opt.value
        const isUnavailable = unavailable?.has(opt.value)
        const isIncompat = !isActive && !isUnavailable && incompatible?.has(opt.value)
        return (
          <button
            key={opt.value}
            type="button"
            role="radio"
            aria-checked={isActive}
            disabled={disabled || isUnavailable}
            title={isUnavailable ? unavailable?.get(opt.value) : undefined}
            onClick={() => onChange(opt.value)}
            className={`cursor-pointer h-7 rounded-md border-none px-3 font-[Geist,sans-serif] text-[13px] transition-colors duration-150 ${
              isUnavailable
                ? `${isActive ? ACTIVE : 'bg-transparent text-[var(--text-secondary)]'} cursor-not-allowed opacity-40`
                : isActive
                  ? ACTIVE
                  : isIncompat
                    ? 'bg-transparent text-[var(--text-secondary)] opacity-50 line-through hover:opacity-70'
                    : 'bg-transparent text-[var(--text-tertiary)] hover:text-[var(--text-primary)]'
            } ${disabled ? 'cursor-not-allowed opacity-50' : ''}`}
          >
            {opt.label}
          </button>
        )
      })}
    </div>
  )
}
