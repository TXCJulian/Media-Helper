import { Component, type ReactNode } from 'react'

interface Props {
  children: ReactNode
}

interface State {
  hasError: boolean
  error: Error | null
}

export default class ErrorBoundary extends Component<Props, State> {
  constructor(props: Props) {
    super(props)
    this.state = { hasError: false, error: null }
  }

  static getDerivedStateFromError(error: Error): State {
    return { hasError: true, error }
  }

  componentDidCatch(error: Error, errorInfo: React.ErrorInfo) {
    console.error('[ErrorBoundary]', error, errorInfo)
  }

  render() {
    if (this.state.hasError) {
      return (
        <div className="mx-auto mt-12 max-w-lg px-6">
          <div className="glass-strong p-6">
            <h2 className="mb-2 text-xl leading-7 font-medium">Something went wrong</h2>
            <p className="mb-6 font-[JetBrains_Mono,monospace] text-[13px] text-red-300">
              {this.state.error?.message}
            </p>
            <button
              onClick={() => this.setState({ hasError: false, error: null })}
              className="h-10 cursor-pointer rounded-lg border-none bg-[var(--text-primary)] px-4 text-sm font-medium text-[var(--bg-base)] transition-opacity duration-150 hover:opacity-90"
            >
              Try again
            </button>
          </div>
        </div>
      )
    }

    return this.props.children
  }
}
