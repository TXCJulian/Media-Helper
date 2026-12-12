export type SourceMedium = 'uhd' | 'bluray' | 'dvd'

export const SOURCE_MEDIUM_STYLE: Record<
  SourceMedium,
  { label: string; className: string; pillClassName: string }
> = {
  uhd: {
    label: 'UHD Blu-ray',
    className: 'source-uhd',
    pillClassName: 'bg-black text-white/85 ring-1 ring-inset ring-white/20',
  },
  bluray: {
    label: 'Blu-ray',
    className: 'source-bluray',
    pillClassName: 'bg-blue-500/20 text-blue-300',
  },
  dvd: {
    label: 'DVD',
    className: 'source-dvd',
    pillClassName: 'bg-slate-200/15 text-slate-200',
  },
}

function dimension(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : 0
}

/**
 * Disc type a rip most likely came from, judged by its probed resolution.
 * Width is checked as well as height so cropped scope films (3840x1600,
 * 1920x800) land on the right disc. Null until the file has been probed.
 */
export function sourceMedium(facts: Record<string, unknown>): SourceMedium | null {
  const width = dimension(facts.width)
  const height = dimension(facts.height)
  if (!width && !height) return null
  if (width > 2560 || height > 1440) return 'uhd'
  if (width > 1024 || height > 576) return 'bluray'
  return 'dvd'
}
