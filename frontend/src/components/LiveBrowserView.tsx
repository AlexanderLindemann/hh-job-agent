import React, { useState, useEffect, useRef } from 'react'
import {
  ShieldCheck,
  Eye
} from 'lucide-react'
import { apiFetch, authorizedMediaUrl } from '@/lib/api'

export interface BrowserLiveState {
  url?: string
  title?: string
  company?: string
  action?: string
  frame?: string // base64 jpeg or png
  screenshotUrl?: string
  timestamp?: string
  score?: number | null
  platform?: string
}

interface LiveBrowserViewProps {
  isRunning: boolean
  currentStage: string | null
  browserState: BrowserLiveState | null
  className?: string
}

export const LiveBrowserView: React.FC<LiveBrowserViewProps> = ({
  isRunning,
  currentStage,
  browserState,
  className = ''
}) => {
  const [imageError, setImageError] = useState(false)
  const [latestScreenshotUrl, setLatestScreenshotUrl] = useState<string | null>(null)
  const [clickRipple, setClickRipple] = useState<{ x: number; y: number } | null>(null)

  const imgRef = useRef<HTMLImageElement>(null)

  // Fallback screenshot polling when no WebSocket frame has arrived yet:
  // кадры сохраняются на мосту независимо от WS, поэтому периодический HTTP-опрос
  // даёт картинку даже при заблокированном WS (LNA-ограничение браузера).
  useEffect(() => {
    if (browserState?.frame) return
    let cancelled = false
    const fetchFallback = async () => {
      try {
        const url = `/api/browser/latest_screenshot?t=${Date.now()}`
        const res = await apiFetch(url)
        if (!cancelled && res.ok) {
          setLatestScreenshotUrl(authorizedMediaUrl(url))
          setImageError(false)
        }
      } catch {
        // ignore
      }
    }
    fetchFallback()
    const intervalId = setInterval(fetchFallback, 3000)
    return () => {
      cancelled = true
      clearInterval(intervalId)
    }
  }, [isRunning, currentStage, browserState?.frame])

  // Re-request a fresh browser frame after 3s without frame updates while pipeline is running
  useEffect(() => {
    if (!isRunning) return
    let cancelled = false
    const requestRefresh = async () => {
      if (cancelled) return
      try {
        await apiFetch('/api/browser/interact', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ type: 'refresh_frame' })
        })
      } catch {
        // ignore
      }
    }
    const intervalId = setInterval(requestRefresh, 3000)
    return () => {
      cancelled = true
      clearInterval(intervalId)
    }
  }, [isRunning, browserState?.frame])

  const activeUrl = browserState?.url || (isRunning ? 'https://hh.ru/applicant/resumes' : '')

  const currentFrameSrc = browserState?.frame
    ? (browserState.frame.startsWith('data:') ? browserState.frame : `data:image/jpeg;base64,${browserState.frame}`)
    : (latestScreenshotUrl && !imageError ? latestScreenshotUrl : null)

  // Dispatch interactive click directly to Playwright
  const handleImageClick = async (e: React.MouseEvent<HTMLImageElement>) => {
    if (!imgRef.current) return
    const rect = imgRef.current.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return

    const relativeX = (e.clientX - rect.left) / rect.width
    const relativeY = (e.clientY - rect.top) / rect.height

    if (relativeX < 0 || relativeX > 1 || relativeY < 0 || relativeY > 1) return

    // Accurate resolution based on vertical monitor portrait frame size
    const naturalW = imgRef.current.naturalWidth || 1080
    const naturalH = imgRef.current.naturalHeight || 1920
    const browserX = Math.round(relativeX * naturalW)
    const browserY = Math.round(relativeY * naturalH)

    // Visual ripple effect at click coordinates
    setClickRipple({ x: relativeX * 100, y: relativeY * 100 })
    setTimeout(() => setClickRipple(null), 600)

    try {
      await apiFetch('/api/browser/interact', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          type: 'click',
          x: browserX,
          y: browserY
        })
      })
    } catch (err) {
      console.warn('Click dispatch error:', err)
    }
  }

  return (
    <div className={`w-full flex flex-col h-full min-h-0 space-y-3 overflow-hidden text-neutral-200 select-none ${className}`}>
      {/* Topbar: Read-only URL bar aligned with the left switcher */}
      <div className="w-full flex items-center bg-neutral-900 px-3 shrink-0 min-h-[38px] h-[38px] gap-2">
        <div className="flex-1 min-w-0 flex items-center text-xs font-mono text-neutral-300">
          <ShieldCheck className="w-3.5 h-3.5 text-white mr-2 shrink-0" />
          <span className="truncate flex-1 select-text" title={activeUrl}>
            {activeUrl || 'about:blank'}
          </span>
        </div>
      </div>

      {/* Screen Viewport: Vertical monitor portrait presentation (natural aspect ratio, no stretching) */}
      <div className="w-full flex-1 min-h-0 h-full relative bg-neutral-950 overflow-y-auto overflow-x-hidden p-1 scrollbar-thin scrollbar-thumb-neutral-800">
        {currentFrameSrc ? (
          <div className="relative w-full inline-block cursor-crosshair">
            <img
              ref={imgRef}
              src={currentFrameSrc}
              alt="Экран браузера"
              onClick={handleImageClick}
              onError={() => setImageError(true)}
              className="w-full h-auto block select-none shadow-2xl border border-neutral-850"
            />

            {/* Click Ripple Indicator */}
            {clickRipple && (
              <div
                className="absolute w-6 h-6 -ml-3 -mt-3 rounded-full border-2 border-white bg-white/30 animate-ping pointer-events-none z-20"
                style={{ left: `${clickRipple.x}%`, top: `${clickRipple.y}%` }}
              />
            )}
          </div>
        ) : (
          <div className="w-full h-full flex flex-col items-center justify-center text-center p-6 text-neutral-500">
            <Eye className="w-8 h-8 opacity-30 mb-2" />
            <span className="text-xs font-mono">
              {isRunning ? 'Загрузка страницы вакансии...' : 'Экран станет активен при запуске отклика'}
            </span>
          </div>
        )}
      </div>
    </div>
  )
}
