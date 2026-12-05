import React, { useState, useEffect, useRef } from 'react'

interface ResizableSplitLayoutProps {
  left: React.ReactNode
  right: React.ReactNode
  defaultSplit?: number // default percentage for left panel, e.g. 58.33
  minLeftPx?: number    // minimum width in px for left panel
  minRightPx?: number   // minimum width in px for right panel
  storageKey?: string   // localStorage key for persistence
  leftClassName?: string
  rightClassName?: string
  className?: string
}

const STORAGE_KEY = 'hh_job_agent_split_ratio'
const DEFAULT_SPLIT = 58.33

export const ResizableSplitLayout: React.FC<ResizableSplitLayoutProps> = ({
  left,
  right,
  defaultSplit = DEFAULT_SPLIT,
  minLeftPx = 360,
  minRightPx = 340,
  storageKey = STORAGE_KEY,
  leftClassName,
  rightClassName,
  className = ''
}) => {
  const containerRef = useRef<HTMLDivElement>(null)

  const [splitRatio, setSplitRatio] = useState<number>(() => {
    if (typeof window !== 'undefined') {
      try {
        const saved = localStorage.getItem(storageKey)
        if (saved) {
          const val = parseFloat(saved)
          if (!isNaN(val) && val >= 15 && val <= 85) {
            return val
          }
        }
      } catch {
        // ignore
      }
    }
    return defaultSplit
  })

  const [isDragging, setIsDragging] = useState(false)
  const [isDesktop, setIsDesktop] = useState(false)

  // Keep latest refs to avoid re-attaching listeners on every pointer move
  const minLeftPxRef = useRef(minLeftPx)
  const minRightPxRef = useRef(minRightPx)
  minLeftPxRef.current = minLeftPx
  minRightPxRef.current = minRightPx

  // Track desktop breakpoint (lg = 1024px)
  useEffect(() => {
    const checkDesktop = () => {
      setIsDesktop(window.innerWidth >= 1024)
    }
    checkDesktop()
    window.addEventListener('resize', checkDesktop)
    return () => window.removeEventListener('resize', checkDesktop)
  }, [])

  // Persist split ratio to localStorage
  useEffect(() => {
    try {
      localStorage.setItem(storageKey, splitRatio.toFixed(2))
    } catch {
      // ignore
    }
  }, [splitRatio, storageKey])

  // Start pointer drag
  const handlePointerDown = (e: React.PointerEvent) => {
    if (e.button !== 0) return
    setIsDragging(true)
    e.preventDefault()
  }

  // Pointer drag listeners with requestAnimationFrame for smooth 60/120fps updates
  useEffect(() => {
    if (!isDragging) return

    let rafId: number | null = null

    const handlePointerMove = (e: PointerEvent) => {
      if (rafId !== null) return

      rafId = requestAnimationFrame(() => {
        rafId = null
        if (!containerRef.current) return

        const rect = containerRef.current.getBoundingClientRect()
        const totalWidth = rect.width
        if (totalWidth <= 0) return

        const currentX = e.clientX - rect.left
        const rawPct = (currentX / totalWidth) * 100

        const minLeftPct = (minLeftPxRef.current / totalWidth) * 100
        const maxLeftPct = ((totalWidth - minRightPxRef.current) / totalWidth) * 100

        const safeMin = Math.min(minLeftPct, 45)
        const safeMax = Math.max(maxLeftPct, safeMin)

        const clamped = Math.min(Math.max(rawPct, safeMin), safeMax)
        setSplitRatio(clamped)
      })
    }

    const handlePointerUp = () => {
      if (rafId !== null) {
        cancelAnimationFrame(rafId)
        rafId = null
      }
      setIsDragging(false)
    }

    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', handlePointerUp)
    window.addEventListener('pointercancel', handlePointerUp)

    const prevCursor = document.body.style.cursor
    const prevUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    return () => {
      if (rafId !== null) {
        cancelAnimationFrame(rafId)
      }
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', handlePointerUp)
      window.removeEventListener('pointercancel', handlePointerUp)
      document.body.style.cursor = prevCursor
      document.body.style.userSelect = prevUserSelect
    }
  }, [isDragging])

  // Reset to default ratio on double-click
  const handleDoubleClick = () => {
    setSplitRatio(defaultSplit)
  }

  // Keyboard accessibility
  const handleKeyDown = (e: React.KeyboardEvent) => {
    const step = e.shiftKey ? 5 : 2
    if (e.key === 'ArrowLeft') {
      e.preventDefault()
      setSplitRatio((prev) => Math.max(15, prev - step))
    } else if (e.key === 'ArrowRight') {
      e.preventDefault()
      setSplitRatio((prev) => Math.min(85, prev + step))
    } else if (e.key === 'Home') {
      e.preventDefault()
      setSplitRatio(20)
    } else if (e.key === 'End') {
      e.preventDefault()
      setSplitRatio(80)
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      setSplitRatio(defaultSplit)
    }
  }

  return (
    <div
      ref={containerRef}
      className={`flex flex-col lg:flex-row items-stretch w-full h-full min-h-0 relative ${
        isDesktop ? 'overflow-hidden' : 'overflow-y-auto'
      } ${className}`}
    >
      {/* Invisible overlay while dragging to guarantee smooth capture across iframes and text */}
      {isDragging && (
        <div className="fixed inset-0 z-50 cursor-col-resize select-none" />
      )}

      {/* Left Column */}
      <div
        style={isDesktop ? { width: `${splitRatio}%` } : undefined}
        className={`w-full shrink-0 min-w-0 ${leftClassName || 'pr-0 lg:pr-3 space-y-5 h-full overflow-y-auto pb-6'}`}
      >
        {left}
      </div>

      {/* Dynamic Drag Handle Divider */}
      <div
        role="separator"
        tabIndex={0}
        aria-orientation="vertical"
        aria-valuenow={Math.round(splitRatio)}
        aria-valuemin={15}
        aria-valuemax={85}
        aria-label="Изменить ширину панелей"
        onPointerDown={handlePointerDown}
        onDoubleClick={handleDoubleClick}
        onKeyDown={handleKeyDown}
        className="hidden lg:flex flex-col items-center justify-center self-stretch w-4 -mx-2 shrink-0 cursor-col-resize select-none group z-20 focus:outline-none relative before:absolute before:inset-y-0 before:-left-2 before:-right-2 before:cursor-col-resize"
        title={`Потяните для изменения размера (двойной клик — сброс ${Math.round(defaultSplit)}%)`}
      >
        {/* Continuous vertical guide line */}
        <div
          className={`w-px h-full transition-colors duration-150 ${
            isDragging
              ? 'bg-neutral-300'
              : 'bg-neutral-800/80 group-hover:bg-neutral-500 group-focus:bg-neutral-400'
          }`}
        />

        {/* Grab Handle Bar */}
        <div
          className={`absolute top-1/2 -translate-y-1/2 py-3 px-1 flex flex-col items-center justify-center gap-1 border transition-colors shadow-sm ${
            isDragging
              ? 'bg-neutral-800 border-neutral-400 text-white'
              : 'bg-neutral-950 border-neutral-800 group-hover:border-neutral-600 text-neutral-400'
          }`}
        >
          <div
            className={`w-1 h-1 transition-colors ${
              isDragging ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
            }`}
          />
          <div
            className={`w-1 h-1 transition-colors ${
              isDragging ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
            }`}
          />
          <div
            className={`w-1 h-1 transition-colors ${
              isDragging ? 'bg-white' : 'bg-neutral-500 group-hover:bg-neutral-200'
            }`}
          />
        </div>

        {/* Live Percentage Badge during Drag */}
        {isDragging && (
          <div className="absolute top-[calc(50%+36px)] left-1/2 -translate-x-1/2 bg-neutral-900 border border-neutral-700 text-neutral-200 font-mono text-[10px] px-1.5 py-0.5 whitespace-nowrap shadow-md pointer-events-none z-30">
            {Math.round(splitRatio)}% / {100 - Math.round(splitRatio)}%
          </div>
        )}
      </div>

      {/* Right Column */}
      <div
        className={`w-full lg:w-auto lg:flex-1 shrink-0 min-w-0 h-full min-h-0 flex flex-col overflow-hidden mt-6 lg:mt-0 ${rightClassName || 'pl-0 lg:pl-3'}`}
      >
        {right}
      </div>
    </div>
  )
}
