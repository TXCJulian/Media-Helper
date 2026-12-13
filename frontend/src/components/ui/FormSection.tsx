import type { ReactNode } from 'react'

interface FormSectionProps {
  label: string
  children: ReactNode
  /** Replaces the default `mb-6` wrapper class. */
  className?: string
}

export default function FormSection({ label, children, className = 'mb-6' }: FormSectionProps) {
  return (
    <div className={className}>
      <div className="mb-3 text-[0.625rem] font-semibold uppercase tracking-[0.12em] text-[var(--text-tertiary)]">
        {label}
      </div>
      {children}
    </div>
  )
}
