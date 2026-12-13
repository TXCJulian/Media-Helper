import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { useMediaQuery } from '@/hooks/useMediaQuery'

type Listener = () => void
const original = window.matchMedia

afterEach(() => {
  window.matchMedia = original
})

describe('useMediaQuery', () => {
  it('returns the current match and follows change events', () => {
    let matches = true
    const listeners = new Set<Listener>()
    window.matchMedia = ((query: string) => ({
      get matches() {
        return matches
      },
      media: query,
      addEventListener: (_: string, l: Listener) => listeners.add(l),
      removeEventListener: (_: string, l: Listener) => listeners.delete(l),
    })) as unknown as typeof window.matchMedia

    const { result, unmount } = renderHook(() => useMediaQuery('(min-width: 1280px)'))
    expect(result.current).toBe(true)
    act(() => {
      matches = false
      listeners.forEach((l) => l())
    })
    expect(result.current).toBe(false)
    unmount()
    expect(listeners.size).toBe(0)
  })

  it('false without matchMedia', () => {
    // jsdom has no matchMedia
    ;(window as { matchMedia?: unknown }).matchMedia = undefined
    const { result } = renderHook(() => useMediaQuery('(min-width: 1280px)'))
    expect(result.current).toBe(false)
  })
})
