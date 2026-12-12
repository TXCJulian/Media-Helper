export type SourceMedium = 'uhd' | 'bluray' | 'dvd'

export const SOURCE_MEDIUM_STYLE: Record<SourceMedium, { label: string; className: string }> = {
  uhd: { label: 'UHD Blu-ray', className: 'source-uhd' },
  bluray: { label: 'Blu-ray', className: 'source-bluray' },
  dvd: { label: 'DVD', className: 'source-dvd' },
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
