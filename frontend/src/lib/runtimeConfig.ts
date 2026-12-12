export interface RuntimeConfig {
  encoderSourceColors?: boolean
}

declare global {
  interface Window {
    __MEDIA_HELPER_CONFIG__?: RuntimeConfig
  }
}

/** Settings written by docker-entrypoint.sh into /runtime-config.js. */
export function runtimeConfig(): RuntimeConfig {
  return (typeof window !== 'undefined' && window.__MEDIA_HELPER_CONFIG__) || {}
}
