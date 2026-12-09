import React, { useState, useEffect, useRef, useImperativeHandle, forwardRef } from 'react'
import { ChevronRight, ChevronLeft } from 'lucide-react'

export interface HorizontalWorkspaceLayoutHandle {
  scrollToStats: () => void
  scrollToLogs: () => void
  scrollToBrowser: () => void
}

interface HorizontalWorkspaceLayoutProps {
  statsPanel: React.ReactNode
  logsPanel: React.ReactNode
  browserPanel: React.ReactNode
  activeView: 'stats' | 'browser'
  onViewChange: (view: 'stats' | 'browser') => void
  isRunning?: boolean
  isBrowserActive?: boolean
  className?: string
}

const STORAGE_KEY = 'hh_job_agent_split_ratio'
const DEFAULT_RATIO = 55.0
const MIN_RATIO = 25.0
const MAX_RATIO = 75.0
const MIN_LEFT_PX = 320
const MIN_LOGS_PX = 340
const MIN_BROWSER_PX = 340

export const HorizontalWorkspaceLayout = forwardRef<
  HorizontalWorkspaceLayoutHandle,
  HorizontalWorkspaceLayoutProps
>(({
  statsPanel,
  logsPanel,
  browserPanel,
  activeView,
  onViewChange,
  isRunning = false,
  isBrowserActive = false,
  className = ''
}, ref) => {
  const containerRef = useRef<HTMLDivElement>(null)
  const [isMobile, setIsMobile] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.matchMedia('(max-width: 1023px)').matches : false
  )
  const [mobileTab, setMobileTab] = useState<'stats' | 'logs' | 'browser'>(() =>
    activeView === 'browser' ? 'browser' : 'stats'
  )

  useEffect(() => {
    if (typeof window === 'undefined') return
    const mq = window.matchMedia('(max-width: 1023px)')
    const onChange = (e: MediaQueryListEvent) => setIsMobile(e.matches)
    setIsMobile(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  useEffect(() => {
    if (activeView === 'browser') {
      setMobileTab('browser')
    }
  }, [activeView])

  // Split ratio for Left/Right outer block width (percentage, 25% - 75%)
  const [splitRatio, setSplitRatio] = useState<number>(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY)
      if (saved) {
        const val = parseFloat(saved)
        if (!isNaN(val) && val >= MIN_RATIO && val <= MAX_RATIO) {
          return val
        }
      }
    } catch {}
    return DEFAULT_RATIO
  })

  const [isDragging, setIsDragging] = useState(false)
  const isDraggingRef = useRef(false)
  isDraggingRef.current = isDragging

  const dragTargetRef = useRef<'div1' | 'div2' | null>(null)
  const splitRatioRef = useRef(splitRatio)
  splitRatioRef.current = splitRatio
  const activeViewRef = useRef(activeView)
  activeViewRef.current = activeView

  // Navigation buttons auto-expand & minimize states
  const [isStatsExpanded, setIsStatsExpanded] = useState(false)
  const [isStatsHovered, setIsStatsHovered] = useState(false)
  const statsTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  const [isBrowserExpanded, setIsBrowserExpanded] = useState(false)
  const [isBrowserHovered, setIsBrowserHovered] = useState(false)
  const browserTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  const prevActiveViewRef = useRef(activeView)
  const prevBrowserActiveRef = useRef(isBrowserActive)
  const isInitialMountRef = useRef(true)

  // Smooth scroll race-condition guard
  const isProgrammaticScrollRef = useRef(false)
  const scrollTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  // Auto-expand label upon view switch or active browser change, then smoothly auto-minimize after 2.8s
  useEffect(() => {
    const isInitial = isInitialMountRef.current
    isInitialMountRef.current = false

    if (activeView === 'browser') {
      setIsStatsExpanded(true)
      if (statsTimerRef.current) clearTimeout(statsTimerRef.current)
      statsTimerRef.current = setTimeout(() => {
        setIsStatsExpanded(false)
      }, 2800)
    } else if (activeView === 'stats' && isBrowserActive) {
      if (isInitial || prevActiveViewRef.current !== 'stats' || !prevBrowserActiveRef.current) {
        setIsBrowserExpanded(true)
        if (browserTimerRef.current) clearTimeout(browserTimerRef.current)
        browserTimerRef.current = setTimeout(() => {
          setIsBrowserExpanded(false)
        }, 2800)
      }
    }

    prevActiveViewRef.current = activeView
    prevBrowserActiveRef.current = isBrowserActive
  }, [activeView, isBrowserActive])

  // Cleanup timers on unmount
  useEffect(() => {
    return () => {
      if (statsTimerRef.current) clearTimeout(statsTimerRef.current)
      if (browserTimerRef.current) clearTimeout(browserTimerRef.current)
      if (scrollTimeoutRef.current) clearTimeout(scrollTimeoutRef.current)
    }
  }, [])

  const handleStatsMouseEnter = () => {
    setIsStatsHovered(true)
  }

  const handleStatsMouseLeave = () => {
    setIsStatsHovered(false)
    if (statsTimerRef.current) {
      clearTimeout(statsTimerRef.current)
      statsTimerRef.current = null
    }
    setIsStatsExpanded(false)
  }

  const handleBrowserMouseEnter = () => {
    setIsBrowserHovered(true)
  }

  const handleBrowserMouseLeave = () => {
    setIsBrowserHovered(false)
    if (browserTimerRef.current) {
      clearTimeout(browserTimerRef.current)
      browserTimerRef.current = null
    }
    setIsBrowserExpanded(false)
  }

  const showStatsFull = isStatsExpanded || isStatsHovered
  const showBrowserFull = isBrowserExpanded || isBrowserHovered

  // Persist split ratio
  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, splitRatio.toFixed(2))
    } catch {}
  }, [splitRatio])

  // Drag listeners with requestAnimationFrame and strict scroll synchronization
  useEffect(() => {
    if (!isDragging) return

    let rafId: number | null = null

    const handlePointerMove = (e: PointerEvent) => {
      if (rafId !== null) return

      rafId = requestAnimationFrame(() => {
        rafId = null
        if (!containerRef.current || !dragTargetRef.current) return
        const rect = containerRef.current.getBoundingClientRect()
        const viewportW = rect.width
        if (viewportW <= 0) return

        const relativeX = e.clientX - rect.left

        // Calculate safe percentage limits based on pixel minimums
        const safeMinPct = Math.max(MIN_RATIO, (MIN_LEFT_PX / viewportW) * 100)
        const safeMaxPct = Math.min(MAX_RATIO, ((viewportW - MIN_LOGS_PX) / viewportW) * 100)
        const actualMin = Math.min(safeMinPct, safeMaxPct)
        const actualMax = Math.max(safeMinPct, safeMaxPct)

        if (dragTargetRef.current === 'div1') {
          // Divider 1: between Stats (left) and Logs (right)
          const pct = (relativeX / viewportW) * 100
          const clamped = Math.min(Math.max(pct, actualMin), actualMax)
          setSplitRatio(clamped)
          // In View 1, scroll position must stay locked at 0
          containerRef.current.scrollLeft = 0
        } else if (dragTargetRef.current === 'div2') {
          // Divider 2: between Logs (left) and Browser (right)
          // In View 2, Logs is on the left (relativeX), Browser is on the right
          // Logs width = 100 - splitRatio = (relativeX / viewportW) * 100
          const pct = (relativeX / viewportW) * 100
          const clampedRatio = Math.min(Math.max(100 - pct, actualMin), actualMax)
          setSplitRatio(clampedRatio)

          // CRITICAL: Synchronously lock scrollLeft to new Stats width so Logs stays pinned to screen left
          const newOffset = (viewportW * clampedRatio) / 100
          containerRef.current.scrollLeft = newOffset
        }
      })
    }

    const handlePointerUp = () => {
      if (rafId !== null) {
        cancelAnimationFrame(rafId)
        rafId = null
      }
      setIsDragging(false)
      isDraggingRef.current = false
      dragTargetRef.current = null
      document.body.style.cursor = ''
      document.body.style.userSelect = ''

      // Sync scrollLeft one last time to ensure exact settling
      if (containerRef.current) {
        const w = containerRef.current.clientWidth
        if (activeViewRef.current === 'browser') {
          containerRef.current.scrollLeft = (w * splitRatioRef.current) / 100
        } else {
          containerRef.current.scrollLeft = 0
        }
      }
    }

    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', handlePointerUp)
    window.addEventListener('pointercancel', handlePointerUp)

    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    return () => {
      if (rafId !== null) cancelAnimationFrame(rafId)
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', handlePointerUp)
      window.removeEventListener('pointercancel', handlePointerUp)
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
    }
  }, [isDragging])

  // Synchronize scrollLeft on window resize
  useEffect(() => {
    const handleResize = () => {
      if (!containerRef.current) return
      const w = containerRef.current.clientWidth
      if (activeViewRef.current === 'browser') {
        containerRef.current.scrollLeft = (w * splitRatioRef.current) / 100
      } else {
        containerRef.current.scrollLeft = 0
      }
    }
    window.addEventListener('resize', handleResize)
    return () => window.removeEventListener('resize', handleResize)
  }, [])

  const startDrag = (target: 'div1' | 'div2') => (e: React.PointerEvent) => {
    if (e.button !== 0) return
    e.preventDefault()
    e.stopPropagation()
    dragTargetRef.current = target
    setIsDragging(true)
    isDraggingRef.current = true
  }

  const resetRatio = () => {
    setSplitRatio(DEFAULT_RATIO)
    if (containerRef.current) {
      if (activeView === 'browser') {
        containerRef.current.scrollLeft = (containerRef.current.clientWidth * DEFAULT_RATIO) / 100
      } else {
        containerRef.current.scrollLeft = 0
      }
    }
  }

  const handleKeyDown = (target: 'div1' | 'div2') => (e: React.KeyboardEvent) => {
    const step = e.shiftKey ? 5 : 2
    if (e.key === 'ArrowLeft') {
      e.preventDefault()
      const newRatio = target === 'div1'
        ? Math.max(MIN_RATIO, splitRatio - step)
        : Math.min(MAX_RATIO, splitRatio + step)
      setSplitRatio(newRatio)
      if (activeView === 'browser' && containerRef.current) {
        containerRef.current.scrollLeft = (containerRef.current.clientWidth * newRatio) / 100
      }
    } else if (e.key === 'ArrowRight') {
      e.preventDefault()
      const newRatio = target === 'div1'
        ? Math.min(MAX_RATIO, splitRatio + step)
        : Math.max(MIN_RATIO, splitRatio - step)
      setSplitRatio(newRatio)
      if (activeView === 'browser' && containerRef.current) {
        containerRef.current.scrollLeft = (containerRef.current.clientWidth * newRatio) / 100
      }
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      resetRatio()
    }
  }

  const scrollToStats = () => {
    if (isMobile) {
      setMobileTab('stats')
      onViewChange('stats')
      return
    }
    if (containerRef.current) {
      isProgrammaticScrollRef.current = true
      if (scrollTimeoutRef.current) clearTimeout(scrollTimeoutRef.current)
      scrollTimeoutRef.current = setTimeout(() => {
        isProgrammaticScrollRef.current = false
      }, 600)
      containerRef.current.scrollTo({ left: 0, behavior: 'smooth' })
      onViewChange('stats')
    }
  }

  const scrollToLogs = () => {
    if (isMobile) {
      setMobileTab('logs')
      onViewChange('stats')
      return
    }
    scrollToStats()
  }

  const scrollToBrowser = () => {
    if (isMobile) {
      setMobileTab('browser')
      onViewChange('browser')
      return
    }
    if (containerRef.current) {
      const w = containerRef.current.clientWidth
      const offset = (w * splitRatio) / 100
      isProgrammaticScrollRef.current = true
      if (scrollTimeoutRef.current) clearTimeout(scrollTimeoutRef.current)
      scrollTimeoutRef.current = setTimeout(() => {
        isProgrammaticScrollRef.current = false
      }, 600)
      containerRef.current.scrollTo({ left: offset, behavior: 'smooth' })
      onViewChange('browser')
    }
  }

  useImperativeHandle(ref, () => ({
    scrollToStats,
    scrollToLogs,
    scrollToBrowser
  }))

  const handleScroll = (e: React.UIEvent<HTMLDivElement>) => {
    if (isProgrammaticScrollRef.current || isDraggingRef.current) return
    const left = e.currentTarget.scrollLeft
    const width = e.currentTarget.clientWidth
    if (width <= 0) return

    const offset = (width * splitRatio) / 100
    const threshold = offset * 0.5
    if (left >= threshold && activeView !== 'browser') {
      onViewChange('browser')
    } else if (left < threshold && activeView !== 'stats') {
      onViewChange('stats')
    }
  }

  const statsWidthPct = splitRatio
  const logsWidthPct = 100 - splitRatio
  const browserWidthPct = splitRatio

  if (isMobile) {
    return (
      <div className={`w-full h-full min-h-0 flex flex-col overflow-hidden ${className}`}>
        <div className="flex-1 min-h-0 overflow-hidden flex flex-col">
          {mobileTab === 'stats'
            ? statsPanel
            : mobileTab === 'logs'
              ? logsPanel
              : browserPanel}
        </div>
        <nav
          aria-label="Навигация разделов"
          className="shrink-0 mt-2 grid grid-cols-3 bg-neutral-900 p-0.5 gap-0.5 border border-neutral-800/80"
        >
          <button
            type="button"
            onClick={() => {
              setMobileTab('stats')
              onViewChange('stats')
            }}
            className={`h-9 flex items-center justify-center gap-1.5 text-xs font-semibold transition-colors cursor-pointer ${
              mobileTab === 'stats'
                ? 'bg-white text-neutral-950 font-bold'
                : 'text-neutral-400 hover:text-white'
            }`}
          >
            {isRunning && (
              <span
                className={`w-1.5 h-1.5 rounded-full animate-pulse ${
                  mobileTab === 'stats' ? 'bg-neutral-950' : 'bg-white'
                }`}
              />
            )}
            <span>Этапы</span>
          </button>
          <button
            type="button"
            onClick={() => {
              setMobileTab('logs')
              onViewChange('stats')
            }}
            className={`h-9 flex items-center justify-center gap-1.5 text-xs font-semibold transition-colors cursor-pointer ${
              mobileTab === 'logs'
                ? 'bg-white text-neutral-950 font-bold'
                : 'text-neutral-400 hover:text-white'
            }`}
          >
            <span>Логи</span>
          </button>
          <button
            type="button"
            onClick={() => {
              setMobileTab('browser')
              onViewChange('browser')
            }}
            className={`h-9 flex items-center justify-center gap-1.5 text-xs font-semibold transition-colors cursor-pointer ${
              mobileTab === 'browser'
                ? 'bg-white text-neutral-950 font-bold'
                : 'text-neutral-400 hover:text-white'
            }`}
          >
            {isBrowserActive && (
              <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
            )}
            <span>Браузер</span>
          </button>
        </nav>
      </div>
    )
  }

  return (
    <div className={`relative w-full h-full min-h-0 select-none overflow-hidden ${className}`}>
      {/* Invisible overlay while dragging to prevent pointer loss across iframes or images */}
      {isDragging && (
        <div className="fixed inset-0 z-50 cursor-col-resize select-none" />
      )}

      {/* Horizontal Scroll Track containing EXACTLY THREE BLOCKS */}
      <div
        ref={containerRef}
        onScroll={handleScroll}
        className={`w-full h-full flex flex-row overflow-x-auto overflow-y-hidden focus:outline-none scrollbar-none ${
          isDragging ? 'scroll-auto' : 'scroll-smooth'
        }`}
        style={{
          scrollSnapType: isDragging ? 'none' : 'x mandatory',
          scrollBehavior: isDragging ? 'auto' : undefined
        }}
      >
        {/* BLOCK 1: Статистика & Пайплайн */}
        <div
          style={{ width: `${statsWidthPct}%`, minWidth: `${MIN_LEFT_PX}px` }}
          className="h-full shrink-0 snap-start flex flex-col min-h-0 overflow-hidden pr-3 pb-2"
        >
          {statsPanel}
        </div>

        {/* DIVIDER 1: Ресайзер между Статистикой и Логами */}
        <div
          role="separator"
          tabIndex={0}
          aria-orientation="vertical"
          aria-valuenow={Math.round(splitRatio)}
          aria-valuemin={MIN_RATIO}
          aria-valuemax={MAX_RATIO}
          aria-label="Изменить ширину панелей статистики и логов"
          onPointerDown={startDrag('div1')}
          onDoubleClick={resetRatio}
          onKeyDown={handleKeyDown('div1')}
          className="hidden lg:flex flex-col items-center justify-center self-stretch w-4 -mx-2 shrink-0 cursor-col-resize select-none group z-20 focus:outline-none relative before:absolute before:inset-y-0 before:-left-2 before:-right-2 before:cursor-col-resize"
          title={`Потяните для изменения размера (двойной клик — сброс ${Math.round(DEFAULT_RATIO)}%)`}
        >
          {/* Continuous vertical guide line */}
          <div
            className={`w-px h-full transition-colors duration-150 ${
              isDragging && dragTargetRef.current === 'div1'
                ? 'bg-neutral-300'
                : 'bg-neutral-800/80 group-hover:bg-neutral-500 group-focus:bg-neutral-400'
            }`}
          />

          {/* Grab Handle Bar */}
          <div
            className={`absolute top-1/2 -translate-y-1/2 py-3 px-1 flex flex-col items-center justify-center gap-1 border transition-colors shadow-sm ${
              isDragging && dragTargetRef.current === 'div1'
                ? 'bg-neutral-800 border-neutral-400 text-white'
                : 'bg-neutral-950 border-neutral-800 group-hover:border-neutral-600 text-neutral-400'
            }`}
          >
            <div
              className={`w-1 h-1 transition-colors ${
                isDragging && dragTargetRef.current === 'div1' ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
              }`}
            />
            <div
              className={`w-1 h-1 transition-colors ${
                isDragging && dragTargetRef.current === 'div1' ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
              }`}
            />
            <div
              className={`w-1 h-1 transition-colors ${
                isDragging && dragTargetRef.current === 'div1' ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
              }`}
            />
          </div>

          {/* Live Percentage Badge during Drag */}
          {isDragging && dragTargetRef.current === 'div1' && (
            <div className="absolute top-[calc(50%+36px)] left-1/2 -translate-x-1/2 bg-neutral-900 border border-neutral-700 text-neutral-200 font-mono text-[10px] px-1.5 py-0.5 whitespace-nowrap shadow-md pointer-events-none z-30">
              {Math.round(splitRatio)}% / {100 - Math.round(splitRatio)}%
            </div>
          )}
        </div>

        {/* BLOCK 2: Логи, Q&A и Интервью (ЕДИНСТВЕННЫЙ БЛОК ЛОГОВ В СИСТЕМЕ) */}
        <div
          style={{ width: `${logsWidthPct}%`, minWidth: `${MIN_LOGS_PX}px` }}
          className={`h-full shrink-0 snap-start overflow-hidden flex flex-col min-w-0 ${
            isDragging ? '' : 'transition-[padding] duration-300'
          } ${
            activeView === 'browser'
              ? 'pl-8 pr-1'
              : 'pl-1 pr-8'
          }`}
        >
          {logsPanel}
        </div>

        {/* DIVIDER 2: Ресайзер между Логами и Браузером */}
        <div
          role="separator"
          tabIndex={0}
          aria-orientation="vertical"
          aria-valuenow={100 - Math.round(splitRatio)}
          aria-valuemin={MIN_RATIO}
          aria-valuemax={MAX_RATIO}
          aria-label="Изменить ширину панелей логов и браузера"
          onPointerDown={startDrag('div2')}
          onDoubleClick={resetRatio}
          onKeyDown={handleKeyDown('div2')}
          className="hidden lg:flex flex-col items-center justify-center self-stretch w-4 -mx-2 shrink-0 cursor-col-resize select-none group z-20 focus:outline-none relative before:absolute before:inset-y-0 before:-left-2 before:-right-2 before:cursor-col-resize"
          title={`Потяните для изменения размера (двойной клик — сброс ${Math.round(DEFAULT_RATIO)}%)`}
        >
          {/* Continuous vertical guide line */}
          <div
            className={`w-px h-full transition-colors duration-150 ${
              isDragging && dragTargetRef.current === 'div2'
                ? 'bg-neutral-300'
                : 'bg-neutral-800/80 group-hover:bg-neutral-500 group-focus:bg-neutral-400'
            }`}
          />

          {/* Grab Handle Bar */}
          <div
            className={`absolute top-1/2 -translate-y-1/2 py-3 px-1 flex flex-col items-center justify-center gap-1 border transition-colors shadow-sm ${
              isDragging && dragTargetRef.current === 'div2'
                ? 'bg-neutral-800 border-neutral-400 text-white'
                : 'bg-neutral-950 border-neutral-800 group-hover:border-neutral-600 text-neutral-400'
            }`}
          >
            <div
              className={`w-1 h-1 transition-colors ${
                isDragging && dragTargetRef.current === 'div2' ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
              }`}
            />
            <div
              className={`w-1 h-1 transition-colors ${
                isDragging && dragTargetRef.current === 'div2' ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
              }`}
            />
            <div
              className={`w-1 h-1 transition-colors ${
                isDragging && dragTargetRef.current === 'div2' ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
              }`}
            />
          </div>

          {/* Live Percentage Badge during Drag */}
          {isDragging && dragTargetRef.current === 'div2' && (
            <div className="absolute top-[calc(50%+36px)] left-1/2 -translate-x-1/2 bg-neutral-900 border border-neutral-700 text-neutral-200 font-mono text-[10px] px-1.5 py-0.5 whitespace-nowrap shadow-md pointer-events-none z-30">
              {100 - Math.round(splitRatio)}% / {Math.round(splitRatio)}%
            </div>
          )}
        </div>

        {/* BLOCK 3: Окно Браузера Агента */}
        <div
          style={{ width: `${browserWidthPct}%`, minWidth: `${MIN_BROWSER_PX}px` }}
          className="h-full shrink-0 overflow-hidden flex flex-col pl-3 pr-1"
        >
          {browserPanel}
        </div>
      </div>

      {/* Floating Edge Navigation Button: Браузер (белая кнопка справа) */}
      {activeView === 'stats' && (
        <button
          type="button"
          onClick={() => {
            handleBrowserMouseLeave()
            scrollToBrowser()
          }}
          onMouseEnter={handleBrowserMouseEnter}
          onMouseLeave={handleBrowserMouseLeave}
          className={`group absolute right-0 top-1/2 -translate-y-1/2 z-30 bg-white hover:bg-neutral-50 text-neutral-950 font-bold h-10 shadow-[0_2px_14px_rgba(0,0,0,0.35)] flex items-center border-y border-l border-neutral-300/80 rounded-l-md cursor-pointer select-none overflow-hidden transition-[width,box-shadow,background-color] duration-350 ease-[cubic-bezier(0.16,1,0.3,1)] ${
            showBrowserFull ? 'w-[118px]' : 'w-8'
          }`}
          title={showBrowserFull ? 'Перейти к окну браузера агента' : 'Браузер'}
          aria-label="Браузер"
        >
          {/* Softly Sliding & Fading Text Label */}
          <div
            className={`overflow-hidden whitespace-nowrap flex items-center pl-3 shrink-0 gap-1.5 ${
              showBrowserFull
                ? 'opacity-100 translate-x-0 transition-[opacity,transform] duration-250 delay-75 ease-out'
                : 'opacity-0 translate-x-3 transition-[opacity,transform] duration-150 ease-in pointer-events-none'
            }`}
          >
            {isBrowserActive && (
              <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
            )}
            <span className="font-bold text-[11px] tracking-wider uppercase text-neutral-950">
              Браузер
            </span>
          </div>

          {/* Dedicated Fixed Anchor Slot for the Arrow (NEVER MOVES OR JUMPS) */}
          <div className="w-8 h-full flex items-center justify-center shrink-0 ml-auto relative">
            {isBrowserActive && !showBrowserFull && (
              <span className="absolute top-2 right-2 w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
            )}
            <ChevronRight className="w-4 h-4 stroke-[2.5] text-neutral-950 transition-transform duration-200 group-hover:translate-x-0.5" />
          </div>
        </button>
      )}

      {/* Floating Edge Navigation Button: Статистика (белая кнопка слева, когда находимся в браузере) */}
      {activeView === 'browser' && (
        <button
          type="button"
          onClick={() => {
            handleStatsMouseLeave()
            scrollToStats()
          }}
          onMouseEnter={handleStatsMouseEnter}
          onMouseLeave={handleStatsMouseLeave}
          className={`group absolute left-0 top-1/2 -translate-y-1/2 z-30 bg-white hover:bg-neutral-50 text-neutral-950 font-bold h-10 shadow-[0_2px_14px_rgba(0,0,0,0.35)] flex items-center border-y border-r border-neutral-300/80 rounded-r-md cursor-pointer select-none overflow-hidden transition-[width,box-shadow,background-color] duration-350 ease-[cubic-bezier(0.16,1,0.3,1)] ${
            showStatsFull ? 'w-[124px]' : 'w-8'
          }`}
          title={showStatsFull ? 'Вернуться к статистике' : 'Статистика'}
          aria-label="Статистика"
        >
          {/* Dedicated Fixed Anchor Slot for the Arrow (NEVER MOVES OR JUMPS) */}
          <div className="w-8 h-full flex items-center justify-center shrink-0">
            <ChevronLeft className="w-4 h-4 stroke-[2.5] text-neutral-950 transition-transform duration-200 group-hover:-translate-x-0.5" />
          </div>

          {/* Softly Sliding & Fading Text Label */}
          <div
            className={`overflow-hidden whitespace-nowrap flex items-center pr-3 shrink-0 ${
              showStatsFull
                ? 'opacity-100 translate-x-0 transition-[opacity,transform] duration-250 delay-75 ease-out'
                : 'opacity-0 -translate-x-3 transition-[opacity,transform] duration-150 ease-in pointer-events-none'
            }`}
          >
            <span className="font-bold text-[11px] tracking-wider uppercase text-neutral-950">
              Статистика
            </span>
          </div>
        </button>
      )}
    </div>
  )
})

HorizontalWorkspaceLayout.displayName = 'HorizontalWorkspaceLayout'
