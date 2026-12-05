import React, { useRef } from 'react'

export interface StagesModeSwitcherProps {
  activeMode: 'stages' | 'deferred'
  theme: 'dark' | 'light'
  deferredCount: number
  isDeferredRunning?: boolean
  onSelectStages: () => void
  onSelectDeferred: () => void
}

/**
 * Two-mode segmented switcher between Pipeline Stages and Deferred Messages.
 * Rendered in both front (dark) and back (light) headers of the flip card.
 */
export const StagesModeSwitcher: React.FC<StagesModeSwitcherProps> = ({
  activeMode,
  theme,
  deferredCount,
  isDeferredRunning = false,
  onSelectStages,
  onSelectDeferred
}) => {
  const stagesTabRef = useRef<HTMLButtonElement>(null)
  const deferredTabRef = useRef<HTMLButtonElement>(null)

  const isDark = theme === 'dark'
  const isStagesActive = activeMode === 'stages'
  const isDeferredActive = activeMode === 'deferred'

  const handleKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, current: 'stages' | 'deferred') => {
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      e.preventDefault()
      if (current === 'stages') {
        deferredTabRef.current?.focus()
        onSelectDeferred()
      } else {
        stagesTabRef.current?.focus()
        onSelectStages()
      }
    }
  }

  const containerCls = isDark
    ? 'inline-flex items-center flex-nowrap bg-neutral-900 border border-neutral-800 p-0.5 shrink-0'
    : 'inline-flex items-center flex-nowrap bg-neutral-200/80 border border-neutral-300 p-0.5 shrink-0'

  const baseTabCls =
    'relative px-2.5 py-1 text-[11px] uppercase tracking-wider rounded-none transition-colors cursor-pointer flex items-center gap-1.5 whitespace-nowrap select-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1'

  const getTabCls = (selected: boolean) => {
    if (isDark) {
      return selected
        ? `${baseTabCls} bg-white text-neutral-950 font-bold shadow-sm focus-visible:outline-white after:content-[""] after:absolute after:inset-x-0 after:bottom-0 after:border-b-2 after:border-neutral-950`
        : `${baseTabCls} bg-transparent text-neutral-400 hover:text-white hover:bg-neutral-800/70 font-medium focus-visible:outline-white`
    }
    return selected
      ? `${baseTabCls} bg-neutral-950 text-white font-bold shadow-sm focus-visible:outline-neutral-950 after:content-[""] after:absolute after:inset-x-0 after:bottom-0 after:border-b-2 after:border-white`
      : `${baseTabCls} bg-transparent text-neutral-600 hover:text-neutral-950 hover:bg-neutral-200/80 font-medium focus-visible:outline-neutral-950`
  }

  const getBadgeCls = (selected: boolean) => {
    if (isDark) {
      return selected
        ? 'px-1.5 py-0.5 text-[10px] font-mono font-bold leading-none bg-neutral-950 text-white shrink-0'
        : deferredCount > 0
        ? 'px-1.5 py-0.5 text-[10px] font-mono font-bold leading-none bg-neutral-800 text-neutral-100 shrink-0'
        : 'px-1.5 py-0.5 text-[10px] font-mono font-semibold leading-none bg-neutral-800/60 text-neutral-500 shrink-0'
    }
    return selected
      ? 'px-1.5 py-0.5 text-[10px] font-mono font-bold leading-none bg-white text-neutral-950 shrink-0'
      : 'px-1.5 py-0.5 text-[10px] font-mono font-bold leading-none bg-neutral-300 text-neutral-800 shrink-0'
  }

  const pulseDotCls = isDeferredActive
    ? isDark
      ? 'bg-neutral-950'
      : 'bg-white'
    : isDark
    ? 'bg-white'
    : 'bg-neutral-950'

  return (
    <div role="tablist" aria-label="Режим блока этапов" className={containerCls}>
      <button
        ref={stagesTabRef}
        type="button"
        role="tab"
        aria-selected={isStagesActive}
        tabIndex={isStagesActive ? 0 : -1}
        onClick={onSelectStages}
        onKeyDown={(e) => handleKeyDown(e, 'stages')}
        className={getTabCls(isStagesActive)}
        title="Показать этапы выполнения"
      >
        <span>Этапы выполнения</span>
      </button>

      <button
        ref={deferredTabRef}
        type="button"
        role="tab"
        aria-selected={isDeferredActive}
        tabIndex={isDeferredActive ? 0 : -1}
        onClick={onSelectDeferred}
        onKeyDown={(e) => handleKeyDown(e, 'deferred')}
        className={getTabCls(isDeferredActive)}
        title={`Отложенные сообщения (${deferredCount})`}
      >
        {isDeferredRunning && (
          <span className={`w-1.5 h-1.5 rounded-full animate-pulse shrink-0 ${pulseDotCls}`} />
        )}
        <span>Отложенные сообщения</span>
        <span className={getBadgeCls(isDeferredActive)}>{deferredCount}</span>
      </button>
    </div>
  )
}
