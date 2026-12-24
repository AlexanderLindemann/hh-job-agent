export const API_BASE_STORAGE_KEY = 'hh_agent_api_base'
export const BRIDGE_TOKEN_STORAGE_KEY = 'hh_agent_bridge_token'
export const DEFAULT_LOCAL_API_BASE = 'http://127.0.0.1:8000'
export const AUTH_REQUIRED_EVENT = 'hh-agent-auth-required'
export const WEB_APP_VERSION = typeof __APP_VERSION__ !== 'undefined' ? __APP_VERSION__ : ''

export function compareVersions(a?: string | null, b?: string | null): number {
  const parse = (v?: string | null) =>
    (v || '')
      .replace(/^v/i, '')
      .split('.')
      .map((n) => parseInt(n, 10) || 0)
  const pa = parse(a)
  const pb = parse(b)
  for (let i = 0; i < Math.max(pa.length, pb.length, 3); i++) {
    const diff = (pa[i] || 0) - (pb[i] || 0)
    if (diff !== 0) return diff
  }
  return 0
}

export type BridgeProbeState = 'checking' | 'online' | 'auth_required' | 'degraded' | 'offline'

export interface BridgeHealthResult {
  state: BridgeProbeState
  requiresToken?: boolean
  version?: string
  commit?: string
  platform?: string
  error?: string
}

function normalizeBaseUrl(raw: string): string {
  return raw.trim().replace(/\/+$/, '')
}

export function isLocalOrigin(): boolean {
  if (typeof window === 'undefined') return true
  const host = window.location.hostname.toLowerCase()
  if (host === 'localhost' || host === '127.0.0.1' || host === '::1' || host.endsWith('.local')) {
    return true
  }
  if (/^192\.168\.\d{1,3}\.\d{1,3}$/.test(host) || /^10\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(host)) {
    return true
  }
  const m172 = host.match(/^172\.(\d{1,3})\.\d{1,3}\.\d{1,3}$/)
  if (m172 && Number(m172[1]) >= 16 && Number(m172[1]) <= 31) {
    return true
  }
  return false
}

export function bootstrapBridgeFromUrl(): void {
  if (typeof window === 'undefined') return
  try {
    const hashRaw = window.location.hash.startsWith('#') ? window.location.hash.slice(1) : ''
    const hashParams = new URLSearchParams(hashRaw)
    const searchParams = new URLSearchParams(window.location.search)

    const token = hashParams.get('token') || searchParams.get('token')
    const apiBase = hashParams.get('api') || searchParams.get('api')

    let changed = false
    if (token) {
      localStorage.setItem(BRIDGE_TOKEN_STORAGE_KEY, token.trim())
      hashParams.delete('token')
      searchParams.delete('token')
      changed = true
    }
    if (apiBase) {
      const normalized = normalizeBaseUrl(apiBase)
      if (normalized) {
        localStorage.setItem(API_BASE_STORAGE_KEY, normalized)
      }
      hashParams.delete('api')
      searchParams.delete('api')
      changed = true
    }

    if (changed) {
      const nextSearch = searchParams.toString()
      const nextHash = hashParams.toString()
      const cleanUrl =
        window.location.pathname +
        (nextSearch ? `?${nextSearch}` : '') +
        (nextHash ? `#${nextHash}` : '')
      window.history.replaceState(null, '', cleanUrl)
    }
  } catch {
  }
}

bootstrapBridgeFromUrl()

export function getCustomApiBase(): string {
  if (typeof window === 'undefined') return ''
  try {
    return normalizeBaseUrl(localStorage.getItem(API_BASE_STORAGE_KEY) || '')
  } catch {
    return ''
  }
}

export function setCustomApiBase(url: string): void {
  if (typeof window === 'undefined') return
  const normalized = normalizeBaseUrl(url)
  try {
    if (!normalized) {
      localStorage.removeItem(API_BASE_STORAGE_KEY)
    } else {
      localStorage.setItem(API_BASE_STORAGE_KEY, normalized)
    }
  } catch {
  }
}

export function getBridgeToken(): string {
  if (typeof window === 'undefined') return ''
  try {
    return (localStorage.getItem(BRIDGE_TOKEN_STORAGE_KEY) || '').trim()
  } catch {
    return ''
  }
}

export function setBridgeToken(token: string): void {
  if (typeof window === 'undefined') return
  const trimmed = token.trim()
  try {
    if (!trimmed) {
      localStorage.removeItem(BRIDGE_TOKEN_STORAGE_KEY)
    } else {
      localStorage.setItem(BRIDGE_TOKEN_STORAGE_KEY, trimmed)
    }
  } catch {
  }
}

export function getApiBase(): string {
  const custom = getCustomApiBase()
  if (custom) return custom

  const envBase = normalizeBaseUrl(
    (import.meta as unknown as { env?: Record<string, string | undefined> }).env?.VITE_API_BASE || ''
  )
  if (envBase) return envBase

  if (isLocalOrigin()) return ''
  return DEFAULT_LOCAL_API_BASE
}

export function getDisplayServerAddress(): string {
  const base = getApiBase()
  if (!base) {
    if (typeof window !== 'undefined' && window.location.host) {
      return window.location.host
    }
    return '127.0.0.1:8000'
  }
  try {
    return new URL(base).host
  } catch {
    return base.replace(/^https?:\/\//, '')
  }
}

export function apiUrl(path: string): string {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`
  const base = getApiBase()
  return `${base}${normalizedPath}`
}

export function wsUrl(path: string = '/ws'): string {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`
  const base = getApiBase()
  let url: string
  if (base) {
    const wsBase = base.replace(/^https:\/\//i, 'wss://').replace(/^http:\/\//i, 'ws://')
    url = `${wsBase}${normalizedPath}`
  } else {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    url = `${protocol}//${window.location.host}${normalizedPath}`
  }
  const token = getBridgeToken()
  if (!token) return url
  const sep = url.includes('?') ? '&' : '?'
  return `${url}${sep}token=${encodeURIComponent(token)}`
}

export function authorizedMediaUrl(path: string): string {
  const base = apiUrl(path)
  const token = getBridgeToken()
  if (!token) return base
  const sep = base.includes('?') ? '&' : '?'
  return `${base}${sep}token=${encodeURIComponent(token)}`
}

export async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  const headers = new Headers(init?.headers || {})
  const token = getBridgeToken()
  if (token && !headers.has('X-Bridge-Token')) {
    headers.set('X-Bridge-Token', token)
  }

  const res = await fetch(apiUrl(path), {
    ...init,
    headers
  })

  if (res.status === 401 && typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(AUTH_REQUIRED_EVENT))
  }
  return res
}

export async function probeBridgeHealth(
  baseOverride?: string,
  tokenOverride?: string
): Promise<BridgeHealthResult> {
  const base = baseOverride ? normalizeBaseUrl(baseOverride) : getApiBase()
  const token = tokenOverride !== undefined ? tokenOverride.trim() : getBridgeToken()
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 2500)

  try {
    const healthRes = await fetch(`${base}/api/health`, {
      signal: controller.signal
    })
    const health = await healthRes.json().catch(() => ({}))
    if (healthRes.status === 503 || health.status === 'degraded' || health.db_ok === false) {
      return {
        state: 'degraded',
        requiresToken: Boolean(health.requires_token),
        version: health.version,
        commit: health.commit,
        platform: health.platform,
        error: health.detail || `HTTP ${healthRes.status}`
      }
    }
    if (!healthRes.ok) {
      return { state: 'offline', error: `HTTP ${healthRes.status}` }
    }
    const headers: Record<string, string> = {}
    if (token) headers['X-Bridge-Token'] = token

    const statusRes = await fetch(`${base}/api/status`, {
      headers,
      signal: controller.signal
    })
    if (statusRes.status === 401) {
      return {
        state: 'auth_required',
        requiresToken: true,
        version: health.version,
        commit: health.commit,
        platform: health.platform
      }
    }
    if (statusRes.status >= 500) {
      return {
        state: 'degraded',
        requiresToken: Boolean(health.requires_token),
        version: health.version,
        commit: health.commit,
        platform: health.platform,
        error: `HTTP ${statusRes.status}`
      }
    }
    if (!statusRes.ok) {
      return { state: 'offline', error: `HTTP ${statusRes.status}` }
    }
    return {
      state: 'online',
      requiresToken: Boolean(health.requires_token),
      version: health.version,
      commit: health.commit,
      platform: health.platform
    }
  } catch (err) {
    return {
      state: 'offline',
      error: err instanceof Error ? err.message : String(err)
    }
  } finally {
    window.clearTimeout(timer)
  }
}

export async function readNdjsonStream<T = Record<string, unknown>>(
  res: Response,
  onEvent: (evt: T) => void
): Promise<void> {
  if (!res.ok) {
    const errData = await res.json().catch(() => ({}))
    throw new Error(errData.detail || `HTTP ${res.status}`)
  }
  const reader = res.body?.getReader()
  if (!reader) {
    throw new Error('Поток ответа недоступен')
  }
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = lines.pop() ?? ''
    for (const rawLine of lines) {
      const trimmed = rawLine.trim()
      if (!trimmed) continue
      try {
        onEvent(JSON.parse(trimmed) as T)
      } catch {
      }
    }
  }
  if (buffer.trim()) {
    try {
      onEvent(JSON.parse(buffer.trim()) as T)
    } catch {
    }
  }
}
