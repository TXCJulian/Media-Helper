import { useEffect } from 'react'
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import PanelLayout from '@/components/PanelLayout'
import LogPanel from '@/components/LogPanel'

const noop = () => {}

describe('PanelLayout fill', () => {
  it('panel layout fill sizes to the viewport', () => {
    render(
      <PanelLayout title="T" onBack={noop} fill>
        <p>child</p>
      </PanelLayout>,
    )
    const root = screen.getByTestId('panel-root')
    expect(root.style.height).toBe('100dvh')
    expect(root.style.overflow).toBe('hidden')
    expect(root.style.maxWidth).toBe('')
    expect(screen.getByTestId('panel-content').classList.contains('glass-strong')).toBe(false)
  })

  it('panel layout default unchanged', () => {
    render(
      <PanelLayout title="T" onBack={noop} maxWidth="1100px">
        <p>child</p>
      </PanelLayout>,
    )
    const root = screen.getByTestId('panel-root')
    expect(root.style.maxWidth).toBe('1100px')
    expect(root.style.height).toBe('')
    expect(screen.getByTestId('panel-content').classList.contains('glass-strong')).toBe(true)
  })

  it('panel layout keeps children mounted across fill toggle', () => {
    let mounts = 0
    function Child() {
      useEffect(() => {
        mounts += 1
      }, [])
      return <p>child</p>
    }
    const { rerender } = render(
      <PanelLayout title="T" onBack={noop} fill>
        <Child />
      </PanelLayout>,
    )
    rerender(
      <PanelLayout title="T" onBack={noop} fill={false}>
        <Child />
      </PanelLayout>,
    )
    rerender(
      <PanelLayout title="T" onBack={noop} fill>
        <Child />
      </PanelLayout>,
    )
    expect(mounts).toBe(1)
  })
})

describe('LogPanel fill', () => {
  function body() {
    return document.querySelector('pre')!.parentElement as HTMLElement
  }

  it('log panel fill', () => {
    const { container } = render(<LogPanel log={['a']} error="" hasStarted fill />)
    const root = container.firstElementChild as HTMLElement
    expect(root.classList.contains('mt-6')).toBe(false)
    expect(root.classList.contains('flex-1')).toBe(true)
    expect(body().classList.contains('max-h-[420px]')).toBe(false)
    expect(body().classList.contains('flex-1')).toBe(true)
  })

  it('log panel default unchanged', () => {
    const { container } = render(<LogPanel log={['a']} error="" hasStarted />)
    const root = container.firstElementChild as HTMLElement
    expect(root.classList.contains('mt-6')).toBe(true)
    expect(body().classList.contains('max-h-[420px]')).toBe(true)
  })
})
