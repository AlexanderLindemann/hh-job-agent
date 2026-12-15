import React from 'react'
import { Clock, ChevronDown, CheckCircle2, Circle } from 'lucide-react'
import { cn } from '@/lib/utils'
import { StagesModeSwitcher } from './StagesModeSwitcher'

export interface SubStage {
  id: string
  substage_id: string
  name: string
  channel_type: string
  channel_target?: string
  icon?: string
  enabled: boolean
  is_custom?: boolean
  description?: string
  queue_count?: number
}

export interface Stage {
  id: string
  name: string
  platform: string
  description: string
  enabled: boolean
  login_command: string[] | null
  icon?: string
  color?: string
  is_custom?: boolean
  url?: string
  period?: string
  queue_count?: number
  needs_login?: boolean
  substages?: SubStage[]
}

export interface PeriodOption {
  value: string
  label: string
  shortLabel: string
  desc: string
}

export const PERIOD_OPTIONS: PeriodOption[] = [
  { value: '1', label: '1 день', shortLabel: '1д', desc: 'За последние 24 часа' },
  { value: '2', label: '2 дня', shortLabel: '2д', desc: 'За последние 48 часов' },
  { value: '3', label: '3 дня', shortLabel: '3д', desc: 'За последние 3 дня' },
  { value: '7', label: '1 неделя', shortLabel: '7д', desc: 'За последнюю неделю' },
  { value: '14', label: '2 недели', shortLabel: '14д', desc: 'За последние 2 недели' },
  { value: '21', label: '3 недели', shortLabel: '21д', desc: 'За последние 3 недели' },
  { value: '30', label: '1 месяц', shortLabel: '30д', desc: 'За последний месяц' },
  { value: 'all', label: 'Бесконечно', shortLabel: '∞', desc: 'Без ограничений по дате' },
]

export const getDefaultPeriodForStage = (stageId: string): string => {
  if (stageId === 'deferred') return 'all'
  if (stageId === 'gmail') return 'all'
  if (stageId === 'hh') return '3'
  if (stageId === 'telegram') return '3'
  if (stageId === 'habr') return '7'
  if (stageId === 'getmatch') return '7'
  if (stageId === 'hirify') return '1'
  if (stageId === 'linkedin') return '1'
  if (stageId === 'hh_chats') return '3'
  return 'all'
}

interface PipelineOrchestratorProps {
  stages: Stage[]
  onReorder: (newStages: Stage[]) => void
  onToggle: (id: string) => void
  onToggleAll?: (enabled: boolean) => void
  onRunSingle: (id: string) => void
  onLogin: (id: string) => void
  onAddCustomStage?: (url: string) => void
  onDeleteStage?: (id: string) => void
  onChangePeriod?: (id: string, period: string) => void
  onToggleSubstage?: (parentStageId: string, substageId: string) => void
  onReorderSubstages?: (parentStageId: string, newSubstages: SubStage[]) => void
  onAddTelegramSubstage?: (channel: string) => void
  onDeleteSubstage?: (parentStageId: string, substageId: string) => void
  onOpenDeferredDetails?: () => void
  deferredCount?: number
  isDeferredRunning?: boolean
  currentStage: string | null
  stageStatuses: Record<string, string>
  isRunning: boolean
}

const STAGE_PILL_BTN_BASE_CLS =
  'h-6 px-2.5 text-[11px] leading-none rounded-full transition-colors font-medium flex items-center justify-center cursor-pointer select-none disabled:opacity-30'
const STAGE_PILL_BTN_CLS = `${STAGE_PILL_BTN_BASE_CLS} bg-neutral-800/80 text-neutral-300 hover:text-white hover:bg-neutral-700`

export const PipelineOrchestrator: React.FC<PipelineOrchestratorProps> = ({
  stages,
  onReorder,
  onToggle,
  onToggleAll,
  onRunSingle,
  onLogin,
  onAddCustomStage,
  onDeleteStage,
  onChangePeriod,
  onToggleSubstage,
  onReorderSubstages,
  onAddTelegramSubstage,
  onDeleteSubstage,
  onOpenDeferredDetails,
  deferredCount = 0,
  isDeferredRunning = false,
  currentStage,
  stageStatuses,
  isRunning
}) => {
  const [draggedIndex, setDraggedIndex] = React.useState<number | null>(null)
  const [openPeriodMenuId, setOpenPeriodMenuId] = React.useState<string | null>(null)
  const [expandedStages, setExpandedStages] = React.useState<Record<string, boolean>>({
    telegram: true
  })
  const menuRef = React.useRef<HTMLDivElement>(null)
  const [customUrlInput, setCustomUrlInput] = React.useState('')
  const [newTgChannel, setNewTgChannel] = React.useState('')
  const [inputError, setInputError] = React.useState<string | null>(null)
  const inputRef = React.useRef<HTMLInputElement>(null)

  const toggleExpandStage = (stageId: string) => {
    setExpandedStages((prev) => ({
      ...prev,
      [stageId]: !prev[stageId]
    }))
  }

  const moveSubstage = (stageId: string, subIndex: number, direction: 'up' | 'down') => {
    if (isRunning) return
    const stage = stages.find((s) => s.id === stageId)
    if (!stage || !stage.substages) return
    const targetIndex = direction === 'up' ? subIndex - 1 : subIndex + 1
    if (targetIndex < 0 || targetIndex >= stage.substages.length) return

    if (stageId === 'telegram') {
      const atsIdx = stage.substages.findIndex((s) => s.channel_type === 'ats' || s.id === 'telegram_ats')
      if (atsIdx !== -1) {
        if (subIndex === atsIdx) return
        if (targetIndex >= atsIdx) return
      }
    }

    const updatedSubs = [...stage.substages]
    const [moved] = updatedSubs.splice(subIndex, 1)
    updatedSubs.splice(targetIndex, 0, moved)

    if (onReorderSubstages) {
      onReorderSubstages(stageId, updatedSubs)
    } else {
      const updatedStages = stages.map((s) =>
        s.id === stageId ? { ...s, substages: updatedSubs } : s
      )
      onReorder(updatedStages)
    }
  }

  const handleToggleSubstageClick = (stageId: string, substageId: string) => {
    if (isRunning) return
    if (onToggleSubstage) {
      onToggleSubstage(stageId, substageId)
    } else {
      const updatedStages = stages.map((s) => {
        if (s.id !== stageId || !s.substages) return s
        const updatedSubs = s.substages.map((sub) =>
          sub.id === substageId || sub.substage_id === substageId
            ? { ...sub, enabled: !sub.enabled }
            : sub
        )
        return { ...s, substages: updatedSubs }
      })
      onReorder(updatedStages)
    }
  }

  React.useEffect(() => {
    if (!openPeriodMenuId) return
    const handleClickOutside = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setOpenPeriodMenuId(null)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [openPeriodMenuId])

  const handleAddSubmit = (e?: React.SyntheticEvent) => {
    if (e) e.preventDefault()
    const trimmed = customUrlInput.trim()
    if (!trimmed) return

    let normalized = trimmed
    if (!/^https?:\/\//i.test(normalized)) {
      normalized = `https://${normalized}`
    }

    try {
      const parsed = new URL(normalized)
      if (!parsed.hostname || !parsed.hostname.includes('.')) {
        setInputError('Введите корректный веб-адрес')
        return
      }
    } catch {
      setInputError('Введите корректный URL')
      return
    }

    setInputError(null)
    setCustomUrlInput('')
    if (onAddCustomStage) {
      onAddCustomStage(normalized)
    }
  }

  const handlePasteFromClipboard = async (e: React.MouseEvent) => {
    e.preventDefault()
    e.stopPropagation()
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.readText) {
        const text = await navigator.clipboard.readText()
        if (text && text.trim()) {
          setCustomUrlInput(text.trim())
          if (inputError) setInputError(null)
          inputRef.current?.focus()
          return
        }
      }
    } catch {
    }
    inputRef.current?.focus()
  }

  const handleDragStart = (e: React.DragEvent, index: number) => {
    if (isRunning) return
    setDraggedIndex(index)
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', `${index}`)
  }

  const handleDragOver = (e: React.DragEvent, index: number) => {
    e.preventDefault()
    if (draggedIndex === null || draggedIndex === index || isRunning) return
    const updated = [...stages]
    const [moved] = updated.splice(draggedIndex, 1)
    updated.splice(index, 0, moved)
    setDraggedIndex(index)
    onReorder(updated)
  }

  const handleDragEnd = () => {
    setDraggedIndex(null)
  }

  const allEnabled = stages.length > 0 && stages.every((s) => s.enabled)

  const shouldHighlightLogin = (stage: Stage): boolean => {
    if (!stage.login_command) return false
    if (currentStage === `login_${stage.id}`) return false
    if (stageStatuses[stage.id] === 'auth_required') return true
    if (stageStatuses[stage.id] === 'success') return false
    if (!stage.enabled) return false
    return Boolean(stage.needs_login)
  }

  const handleToggleAll = () => {
    if (isRunning || stages.length === 0) return
    const targetState = !allEnabled
    if (onToggleAll) {
      onToggleAll(targetState)
    } else {
      const updated = stages.map((s) => ({ ...s, enabled: targetState }))
      onReorder(updated)
    }
  }

  return (
    <div className="h-full flex flex-col bg-neutral-950 px-0 pt-0.5 pb-0 rounded-none overflow-hidden">
      <div className="flex items-center justify-between gap-2 pb-3.5 text-xs text-neutral-400 shrink-0 flex-wrap">
        <StagesModeSwitcher
          activeMode="stages"
          theme="dark"
          deferredCount={deferredCount}
          isDeferredRunning={isDeferredRunning}
          onSelectStages={() => {}}
          onSelectDeferred={() => onOpenDeferredDetails?.()}
        />
        <div className="flex items-center gap-2 ml-auto shrink-0">
          <span className="font-mono text-neutral-400">
            Активно: {stages.filter((s) => s.enabled).length} / {stages.length}
          </span>
          <button
            type="button"
            disabled={isRunning || stages.length === 0}
            onClick={handleToggleAll}
            className={`relative inline-flex h-4 w-7 shrink-0 cursor-pointer items-center rounded-full transition-colors ${
              allEnabled
                ? 'bg-white'
                : 'bg-black border border-neutral-700'
            }`}
            title={allEnabled ? 'Отключить все этапы' : 'Включить все этапы'}
          >
            <span
              className={`inline-block h-2.5 w-2.5 rounded-full transition-transform ${
                allEnabled
                  ? 'translate-x-3.5 bg-black'
                  : 'translate-x-0.5 bg-neutral-500'
              }`}
            />
          </button>
        </div>
      </div>

      <div className="flex-1 min-h-0 overflow-y-auto pr-1.5 transition-all duration-300 scroll-dark">
        <div className="w-full pl-0.5">
          {stages.map((stage, idx) => {
            const hasSubstages = stage.id === 'telegram' || Boolean(stage.substages && stage.substages.length > 0)
            const isExpanded = Boolean(expandedStages[stage.id])
            const status = stageStatuses[stage.id] || 'idle'
            const isCompleted = status === 'success'
            const isThisRunning =
              currentStage === stage.id ||
              Boolean(stage.substages?.some((sub) => sub.id === currentStage || sub.substage_id === currentStage)) ||
              currentStage === `login_${stage.id}`
            const isExcluded = !stage.enabled
            const activePeriod = stage.period || getDefaultPeriodForStage(stage.id)
            const currentOption =
              PERIOD_OPTIONS.find((opt) => opt.value === activePeriod) || PERIOD_OPTIONS[PERIOD_OPTIONS.length - 1]
            const nextStage = idx < stages.length - 1 ? stages[idx + 1] : null
            const isNextActiveOrDone = Boolean(
              nextStage &&
                (stageStatuses[nextStage.id] === 'success' ||
                  currentStage === nextStage.id ||
                  nextStage.substages?.some((sub) => sub.id === currentStage || sub.substage_id === currentStage) ||
                  currentStage === `login_${nextStage.id}`)
            )
            const isThisActiveOrDone = isCompleted || isThisRunning

            return (
              <div
                key={stage.id}
                draggable={!isRunning}
                onDragStart={(e) => handleDragStart(e, idx)}
                onDragOver={(e) => handleDragOver(e, idx)}
                onDragEnd={handleDragEnd}
                className={cn(
                  'flex transition-opacity duration-200 select-none',
                  stage.is_custom && 'animate-slide-down',
                  draggedIndex === idx && 'opacity-20'
                )}
              >
                <div className="flex flex-col items-center shrink-0">
                  {idx > 0 ? (
                    <div
                      className={cn(
                        'w-[1.5px] h-3 shrink-0',
                        isThisActiveOrDone ? 'bg-white/70' : 'bg-neutral-700/80'
                      )}
                    />
                  ) : (
                    <div className="h-3 shrink-0" />
                  )}

                  {isCompleted ? (
                    <CheckCircle2 className="h-5 w-5 shrink-0 text-white/80" />
                  ) : isThisRunning ? (
                    <Circle className="h-5 w-5 shrink-0 text-white fill-white/20 animate-pulse" />
                  ) : status === 'error' || status === 'auth_required' ? (
                    <Circle className="h-5 w-5 shrink-0 text-neutral-200 fill-neutral-400/25" />
                  ) : isExcluded ? (
                    <Circle
                      className="h-5 w-5 shrink-0 text-neutral-700"
                      aria-label="Этап выключен"
                    />
                  ) : (
                    <Circle className="h-5 w-5 shrink-0 text-neutral-500" />
                  )}

                  {idx < stages.length - 1 && (
                    <div
                      className={cn(
                        'w-[1.5px] grow',
                        isNextActiveOrDone ? 'bg-white/70' : 'bg-neutral-700/80'
                      )}
                    />
                  )}
                </div>

                <div
                  className={cn(
                    'ml-3.5 flex-1 min-w-0',
                    idx < stages.length - 1 ? 'pb-2.5' : 'pb-1'
                  )}
                >
                  <div
                    className={cn(
                      'flex items-center gap-3 px-3.5 py-2.5 rounded-lg transition-colors duration-200',
                      isThisRunning
                        ? 'bg-neutral-800/90 text-white'
                        : isExcluded
                          ? 'bg-neutral-900/40 hover:bg-neutral-900/60'
                          : 'bg-neutral-900/80 hover:bg-neutral-900'
                    )}
                  >
                    <span
                      className="cursor-grab active:cursor-grabbing text-neutral-600 hover:text-neutral-300 font-mono text-xs shrink-0 select-none"
                      title="Потяните для изменения порядка"
                    >
                      ::
                    </span>

                    <span className="font-mono text-xs text-neutral-500 shrink-0 w-4 text-center">
                      {idx + 1}
                    </span>

                    <div className="flex-1 min-w-0 flex items-center gap-2">
                      {stage.is_custom ? (
                        <div className="min-w-0 flex items-center gap-2 flex-1">
                          <span className="text-[10px] uppercase font-mono px-1.5 py-0.5 rounded bg-neutral-800 text-neutral-300 shrink-0 font-bold">
                            САЙТ
                          </span>
                          <a
                            href={stage.url || stage.name}
                            target="_blank"
                            rel="noreferrer"
                            onClick={(e) => e.stopPropagation()}
                            className={cn(
                              'text-[13px] font-mono truncate underline-offset-2 hover:underline transition-colors',
                              isExcluded
                                ? 'text-neutral-500 hover:text-neutral-300'
                                : 'text-neutral-100 hover:text-white'
                            )}
                            title={stage.url || stage.name}
                          >
                            {stage.url || stage.name}
                          </a>
                        </div>
                      ) : (
                        <span
                          className={cn(
                            'text-[13px] truncate',
                            isThisRunning
                              ? 'text-white font-semibold'
                              : isExcluded
                                ? 'text-neutral-500 font-medium'
                                : 'text-neutral-100 font-medium'
                          )}
                        >
                          {stage.name}
                        </span>
                      )}

                      {hasSubstages && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation()
                            toggleExpandStage(stage.id)
                          }}
                          className="p-0.5 text-neutral-400 hover:text-white transition-colors cursor-pointer flex items-center justify-center shrink-0"
                          title={isExpanded ? 'Свернуть подэтапы' : 'Раскрыть подэтапы'}
                          aria-label={isExpanded ? 'Свернуть подэтапы' : 'Раскрыть подэтапы'}
                        >
                          <ChevronDown
                            className={cn(
                              'w-3.5 h-3.5 text-neutral-400 hover:text-white transition-transform duration-300 ease-in-out',
                              isExpanded && 'rotate-180 text-white'
                            )}
                          />
                        </button>
                      )}
                    </div>

                    {stage.queue_count !== undefined && stage.queue_count > 0 && (
                      <span
                        className="font-mono text-xs text-neutral-400 font-medium select-none shrink-0"
                        title={`В очереди откликов: ${stage.queue_count}`}
                      >
                        {stage.queue_count}
                      </span>
                    )}

                    <div className="flex items-center gap-1.5 shrink-0">
                      {stage.login_command && (
                        <button
                          type="button"
                          disabled={isRunning}
                          onClick={() => onLogin(stage.id)}
                          className={
                            shouldHighlightLogin(stage)
                              ? `${STAGE_PILL_BTN_CLS} login-btn-blink`
                              : STAGE_PILL_BTN_CLS
                          }
                          title={
                            shouldHighlightLogin(stage)
                              ? `Требуется авторизация — нажмите «Логин» (${stage.name})`
                              : undefined
                          }
                        >
                          Логин
                        </button>
                      )}

                      <div className="relative">
                        <button
                          type="button"
                          disabled={isRunning}
                          onClick={(e) => {
                            e.stopPropagation()
                            setOpenPeriodMenuId(openPeriodMenuId === stage.id ? null : stage.id)
                          }}
                          className={`${STAGE_PILL_BTN_BASE_CLS} font-mono gap-1 ${
                            openPeriodMenuId === stage.id
                              ? 'bg-neutral-700 text-white'
                              : 'bg-neutral-800/80 hover:bg-neutral-700 text-neutral-300 hover:text-white'
                          }`}
                          title={`Срок поиска/анализа: ${currentOption.label} (${currentOption.desc})`}
                          aria-label={`Выбрать срок поиска для ${stage.name}`}
                        >
                          <Clock className="w-2.5 h-2.5 text-neutral-400 shrink-0" />
                          <span className="text-[10px] font-mono font-medium">{currentOption.shortLabel}</span>
                        </button>

                        {openPeriodMenuId === stage.id && (
                          <div
                            ref={menuRef}
                            className={`absolute right-0 ${
                              idx >= Math.max(0, stages.length - 2) ? 'bottom-full mb-1.5' : 'top-full mt-1.5'
                            } w-48 bg-neutral-900 border border-neutral-800 rounded-lg shadow-2xl py-1 z-50 animate-in fade-in zoom-in-95 duration-100`}
                            onClick={(e) => e.stopPropagation()}
                          >
                            <div className="px-2.5 py-1 text-[10px] font-semibold text-neutral-400 uppercase tracking-wider border-b border-neutral-800 flex items-center justify-between">
                              <span>Срок анализа</span>
                              <span className="text-neutral-500 font-mono text-[9px] truncate max-w-[80px]">
                                {stage.name}
                              </span>
                            </div>
                            <div className="py-0.5">
                              {PERIOD_OPTIONS.map((opt) => {
                                const isSelected = activePeriod === opt.value
                                return (
                                  <button
                                    key={opt.value}
                                    type="button"
                                    onClick={() => {
                                      setOpenPeriodMenuId(null)
                                      if (onChangePeriod) {
                                        onChangePeriod(stage.id, opt.value)
                                      } else {
                                        const updated = stages.map((s) =>
                                          s.id === stage.id ? { ...s, period: opt.value } : s
                                        )
                                        onReorder(updated)
                                      }
                                    }}
                                    className={`w-full flex items-center justify-between px-2.5 py-1.5 text-xs text-left transition-colors cursor-pointer ${
                                      isSelected
                                        ? 'bg-neutral-800 text-white font-medium'
                                        : 'text-neutral-300 hover:bg-neutral-850 hover:text-white'
                                    }`}
                                  >
                                    <div className="flex items-center gap-2">
                                      <span className="font-mono text-[10px] w-6 text-neutral-400">
                                        {opt.shortLabel}
                                      </span>
                                      <span>{opt.label}</span>
                                    </div>
                                    {isSelected && <span className="text-white text-xs">✓</span>}
                                  </button>
                                )
                              })}
                            </div>
                          </div>
                        )}
                      </div>

                      <button
                        type="button"
                        disabled={isRunning}
                        onClick={() => onRunSingle(stage.id)}
                        className={STAGE_PILL_BTN_CLS}
                        title="Запустить только этот этап"
                      >
                        <svg className="w-2.5 h-2.5 fill-white text-white" viewBox="0 0 24 24">
                          <polygon points="6 4 20 12 6 20 6 4" />
                        </svg>
                      </button>

                      {stage.is_custom && onDeleteStage && (
                        <button
                          type="button"
                          disabled={isRunning}
                          onClick={() => onDeleteStage(stage.id)}
                          className={`${STAGE_PILL_BTN_CLS} px-1.5 text-neutral-400`}
                          title="Удалить этот этап"
                          aria-label="Удалить этап"
                        >
                          <svg className="w-3 h-3 stroke-current" fill="none" viewBox="0 0 24 24" strokeWidth={2}>
                            <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
                          </svg>
                        </button>
                      )}

                      <button
                        type="button"
                        disabled={isRunning}
                        onClick={() => onToggle(stage.id)}
                        className={`relative inline-flex h-4 w-7 shrink-0 cursor-pointer items-center rounded-full transition-colors ml-0.5 ${
                          stage.enabled
                            ? 'bg-white'
                            : 'bg-neutral-800'
                        }`}
                        title={stage.enabled ? 'Отключить этап' : 'Включить этап'}
                      >
                        <span
                          className={`inline-block h-2.5 w-2.5 rounded-full transition-transform ${
                            stage.enabled
                              ? 'translate-x-3.5 bg-black'
                              : 'translate-x-0.5 bg-neutral-500'
                          }`}
                        />
                      </button>
                    </div>
                  </div>

                  {hasSubstages && (
                    <div
                      className={`grid transition-[grid-template-rows,opacity] duration-300 ease-in-out ${
                        isExpanded
                          ? 'grid-rows-[1fr] opacity-100'
                          : 'grid-rows-[0fr] opacity-0 pointer-events-none'
                      }`}
                    >
                      <div className="overflow-hidden">
                        <div className="mt-2.5 pl-1">
                          {(stage.substages ?? []).map((sub, subIdx, allSubs) => {
                            const isSubRunning = currentStage === sub.id || currentStage === sub.substage_id
                            const subStatus = stageStatuses[sub.id] || 'idle'
                            const isSubCompleted = subStatus === 'success'
                            const isSubExcluded = !sub.enabled
                            const queueCount = sub.queue_count ?? 0
                            const isAtsSubstage = sub.channel_type === 'ats' || sub.id === 'telegram_ats' || sub.id === 'deferred_ats'
                            const isTelegramStage = stage.id === 'telegram'
                            const atsIdx = isTelegramStage ? allSubs.findIndex((s) => s.channel_type === 'ats' || s.id === 'telegram_ats') : -1
                            const isMoveUpDisabled = isRunning || subIdx === 0 || (isTelegramStage && subIdx === atsIdx)
                            const isMoveDownDisabled = isRunning || subIdx === allSubs.length - 1 || (isTelegramStage && atsIdx !== -1 && (subIdx === atsIdx || subIdx === atsIdx - 1))
                            const nextSub = subIdx < allSubs.length - 1 ? allSubs[subIdx + 1] : null
                            const isNextSubDone = Boolean(
                              nextSub &&
                                (stageStatuses[nextSub.id] === 'success' ||
                                  currentStage === nextSub.id ||
                                  currentStage === nextSub.substage_id)
                            )
                            const isThisSubDone = isSubCompleted || isSubRunning

                            return (
                              <div key={sub.id} className="flex select-none">
                                <div className="flex flex-col items-center shrink-0">
                                  {subIdx > 0 ? (
                                    <div
                                      className={cn(
                                        'w-[1.5px] h-2.5 shrink-0',
                                        isThisSubDone ? 'bg-white/70' : 'bg-neutral-800'
                                      )}
                                    />
                                  ) : (
                                    <div className="h-2.5 shrink-0" />
                                  )}
                                  {isSubCompleted ? (
                                    <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-white/80" />
                                  ) : isSubRunning ? (
                                    <Circle className="h-3.5 w-3.5 shrink-0 text-white fill-white/20 animate-pulse" />
                                  ) : subStatus === 'error' ? (
                                    <Circle className="h-3.5 w-3.5 shrink-0 text-neutral-200 fill-neutral-400/25" />
                                  ) : isSubExcluded ? (
                                    <Circle
                                      className="h-3.5 w-3.5 shrink-0 text-neutral-700"
                                      aria-label="Подэтап выключен"
                                    />
                                  ) : (
                                    <Circle className="h-3.5 w-3.5 shrink-0 text-neutral-500" />
                                  )}
                                  {subIdx < allSubs.length - 1 && (
                                    <div
                                      className={cn(
                                        'w-[1.5px] grow',
                                        isNextSubDone ? 'bg-white/70' : 'bg-neutral-800'
                                      )}
                                    />
                                  )}
                                </div>

                                <div
                                  className={cn(
                                    'ml-2.5 flex-1 min-w-0',
                                    subIdx < allSubs.length - 1 ? 'pb-2' : 'pb-1'
                                  )}
                                >
                                  <div
                                    className={cn(
                                      'flex items-center gap-2.5 px-3 py-2 rounded-md transition-colors',
                                      isSubRunning
                                        ? 'bg-neutral-800/90 text-white'
                                        : isSubExcluded
                                          ? 'bg-neutral-900/30 hover:bg-neutral-900/50'
                                          : 'bg-neutral-900/60 hover:bg-neutral-900/90'
                                    )}
                                  >
                                    <span
                                      className={cn(
                                        'text-xs truncate flex-1 min-w-0',
                                        isSubRunning
                                          ? 'text-white font-semibold'
                                          : isSubExcluded
                                            ? 'text-neutral-500 font-medium'
                                            : 'text-neutral-200 font-medium'
                                      )}
                                      title={sub.description}
                                    >
                                      {sub.name}
                                    </span>

                                    <span
                                      className={cn(
                                        'font-mono text-[11px] shrink-0 select-none',
                                        queueCount > 0
                                          ? isSubExcluded
                                            ? 'text-neutral-500 font-medium'
                                            : 'text-neutral-300 font-medium'
                                          : 'text-neutral-600'
                                      )}
                                      title={`Найдено контактов: ${queueCount}`}
                                    >
                                      {queueCount}
                                    </span>

                                    <div className="flex items-center gap-1 shrink-0">
                                      <button
                                        type="button"
                                        disabled={isMoveUpDisabled}
                                        onClick={() => moveSubstage(stage.id, subIdx, 'up')}
                                        className="h-5 px-1.5 text-[10px] leading-none text-neutral-400 hover:text-white disabled:opacity-20 bg-neutral-800/70 hover:bg-neutral-700 rounded-full transition-colors cursor-pointer"
                                        title="Поднять выше"
                                      >
                                        ↑
                                      </button>
                                      <button
                                        type="button"
                                        disabled={isMoveDownDisabled}
                                        onClick={() => moveSubstage(stage.id, subIdx, 'down')}
                                        className="h-5 px-1.5 text-[10px] leading-none text-neutral-400 hover:text-white disabled:opacity-20 bg-neutral-800/70 hover:bg-neutral-700 rounded-full transition-colors cursor-pointer"
                                        title="Опустить ниже"
                                      >
                                        ↓
                                      </button>

                                      <button
                                        type="button"
                                        disabled={isRunning}
                                        onClick={() => onRunSingle(sub.id)}
                                        className={`${STAGE_PILL_BTN_CLS} h-5 px-2`}
                                        title={`Запустить только этот этап (${sub.name})`}
                                      >
                                        <svg className="w-2.5 h-2.5 fill-white text-white" viewBox="0 0 24 24">
                                          <polygon points="6 4 20 12 6 20 6 4" />
                                        </svg>
                                      </button>

                                      {(isTelegramStage ? !isAtsSubstage : sub.is_custom) && onDeleteSubstage && (
                                        <button
                                          type="button"
                                          disabled={isRunning}
                                          onClick={() => onDeleteSubstage(stage.id, sub.id)}
                                          className={`${STAGE_PILL_BTN_CLS} h-5 px-1.5 text-neutral-400`}
                                          title="Удалить этот канал"
                                          aria-label="Удалить канал"
                                        >
                                          <svg className="w-3 h-3 stroke-current" fill="none" viewBox="0 0 24 24" strokeWidth={2}>
                                            <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
                                          </svg>
                                        </button>
                                      )}

                                      <button
                                        type="button"
                                        disabled={isRunning}
                                        onClick={() => handleToggleSubstageClick(stage.id, sub.id)}
                                        className={`relative inline-flex h-4 w-7 shrink-0 cursor-pointer items-center rounded-full transition-colors ml-0.5 ${
                                          sub.enabled
                                            ? 'bg-white'
                                            : 'bg-neutral-800'
                                        }`}
                                        title={sub.enabled ? 'Отключить этап' : 'Включить этап'}
                                      >
                                        <span
                                          className={`inline-block h-2.5 w-2.5 rounded-full transition-transform ${
                                            sub.enabled
                                              ? 'translate-x-3.5 bg-black'
                                              : 'translate-x-0.5 bg-neutral-500'
                                          }`}
                                        />
                                      </button>
                                    </div>
                                  </div>
                                </div>
                              </div>
                            )
                          })}

                          {stage.id === 'telegram' && onAddTelegramSubstage && (
                            <div className="mt-1.5 flex items-center gap-2 px-3 py-2 rounded-md bg-neutral-900/40">
                              <span className="text-neutral-500 font-mono text-xs font-bold select-none shrink-0">
                                +
                              </span>
                              <form
                                onSubmit={(e) => {
                                  e.preventDefault()
                                  if (newTgChannel.trim()) {
                                    onAddTelegramSubstage(newTgChannel.trim())
                                    setNewTgChannel('')
                                  }
                                }}
                                className="flex-1 flex items-center gap-2 min-w-0"
                              >
                                <input
                                  type="text"
                                  value={newTgChannel}
                                  onChange={(e) => setNewTgChannel(e.target.value)}
                                  placeholder="Добавить канал или группу (https://t.me/..., t.me/c/..., @имя)..."
                                  className="w-full bg-transparent border-b border-dashed border-neutral-800 hover:border-neutral-600 focus:border-neutral-400 py-1 text-xs text-neutral-200 placeholder-neutral-500 focus:outline-none transition-colors font-mono"
                                />
                                <button
                                  type="submit"
                                  disabled={!newTgChannel.trim() || isRunning}
                                  className="h-6 px-2.5 text-[11px] rounded-full bg-neutral-800 hover:bg-neutral-700 text-white disabled:opacity-20 transition-colors font-medium cursor-pointer shrink-0"
                                  title="Добавить канал или группу перед этапом сторонних сайтов ATS"
                                >
                                  Добавить
                                </button>
                              </form>
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  )}
                </div>
              </div>
            )
          })}
        </div>
      </div>

      <div className="shrink-0 pt-3">
        <form
          onSubmit={handleAddSubmit}
          onClick={() => inputRef.current?.focus()}
          className="flex items-center gap-2 bg-neutral-900/80 rounded-lg px-3 py-2 transition-all focus-within:bg-neutral-900 cursor-text select-text"
        >
        <div className="flex items-center text-neutral-500 shrink-0 pointer-events-none">
          <svg className="w-4 h-4 stroke-current" fill="none" viewBox="0 0 24 24" strokeWidth={2}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M13.828 10.172a4 4 0 00-5.656 0l-4 4a4 4 0 105.656 5.656l1.102-1.101m-.758-4.899a4 4 0 005.656 0l4-4a4 4 0 00-5.656-5.656l-1.1 1.1" />
          </svg>
        </div>
        <input
          ref={inputRef}
          type="text"
          inputMode="url"
          autoCapitalize="none"
          autoCorrect="off"
          spellCheck="false"
          value={customUrlInput}
          onChange={(e) => {
            setCustomUrlInput(e.target.value)
            if (inputError) setInputError(null)
          }}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault()
              handleAddSubmit()
            }
          }}
          placeholder="Добавить свой сайт для отклика (https://...)"
          className="flex-1 bg-transparent text-xs text-white placeholder:text-neutral-500 py-0.5 outline-none font-mono focus:outline-none min-w-0 cursor-text select-text caret-white"
          aria-label="URL сайта или вакансии"
        />

        <button
          type="button"
          onClick={handlePasteFromClipboard}
          className="px-1.5 py-0.5 text-neutral-500 hover:text-white transition-colors cursor-pointer bg-transparent border-none flex items-center gap-1 text-[11px] font-mono shrink-0 select-none"
          title="Вставить ссылку из буфера обмена"
          aria-label="Вставить из буфера"
        >
          <svg className="w-3.5 h-3.5 stroke-current" fill="none" viewBox="0 0 24 24" strokeWidth={2}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2" />
          </svg>
          <span className="hidden sm:inline text-[10px]">Вставить</span>
        </button>

        <button
          type="submit"
          disabled={!customUrlInput.trim()}
          className={`p-0.5 transition-all flex items-center justify-center shrink-0 border-none bg-transparent outline-none cursor-pointer ${
            customUrlInput.trim()
              ? 'text-white hover:text-neutral-200 hover:scale-125 active:scale-95'
              : 'text-neutral-600 hover:text-neutral-400'
          }`}
          title="Добавить этап со ссылкой"
          aria-label="Добавить этап со ссылкой"
        >
          <svg
            className="w-5 h-5 stroke-current"
            fill="none"
            viewBox="0 0 24 24"
            strokeWidth={2.5}
          >
            <path strokeLinecap="round" strokeLinejoin="round" d="M12 4.5v15m7.5-7.5h-15" />
          </svg>
        </button>
        </form>

        {inputError && (
          <div className="text-[11px] text-red-400 font-mono px-1 pt-1">
            {inputError}
          </div>
        )}
      </div>
    </div>
  )
}
