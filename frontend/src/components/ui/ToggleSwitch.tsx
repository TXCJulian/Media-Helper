import { useId } from 'react'

interface ToggleSwitchProps {
  checked: boolean
  onChange: (checked: boolean) => void
  disabled?: boolean
  color?: 'blue' | 'indigo' | 'rose' | 'emerald' | 'cyan'
  label: string
}

const colorClasses = {
  blue: 'bg-[var(--accent)] border-[var(--accent)]',
  indigo: 'bg-[var(--accent-2)] border-[var(--accent-2)]',
  rose: 'bg-[var(--accent-3)] border-[var(--accent-3)]',
  emerald: 'bg-[var(--accent-4)] border-[var(--accent-4)]',
  cyan: 'bg-[var(--accent-6)] border-[var(--accent-6)]',
}

export default function ToggleSwitch({
  checked,
  onChange,
  disabled,
  color = 'blue',
  label,
}: ToggleSwitchProps) {
  const id = useId()
  return (
    <div className="flex min-h-8 items-center gap-3">
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-labelledby={id}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={`relative h-5 w-8 shrink-0 cursor-pointer rounded-lg border transition-colors duration-150 ${
          checked ? colorClasses[color] : 'border-[var(--glass-border-hover)] bg-[var(--bg-raised)]'
        } ${disabled ? 'cursor-not-allowed opacity-50' : ''}`}
      >
        <span
          className={`absolute top-[3px] left-[3px] h-3 w-3 rounded-full transition-[transform,background-color] duration-150 ease-[var(--ease)] ${
            checked ? 'translate-x-3 bg-[var(--accent-ink)]' : 'bg-[var(--text-tertiary)]'
          }`}
        />
      </button>
      <span id={id} className="text-sm text-[var(--text-primary)]">
        {label}
      </span>
    </div>
  )
}
