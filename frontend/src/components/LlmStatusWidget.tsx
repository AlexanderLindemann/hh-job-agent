import React, { useState, useEffect, useRef } from 'react'
import { Cpu, Eye, Zap } from 'lucide-react'

export interface ModelSystemInfo {
  arch?: string
  quantization?: string
  runtime?: string
  size?: string
  context?: string
  state?: string
  status?: string
}

export interface ModelLastResponse {
  model?: string
  tokens?: number
  prompt_tokens?: number
  completion_tokens?: number
  reasoning_tokens?: number
  speed_tok_s?: number
  elapsed_sec?: number
  timestamp?: string
  task?: string
}

export interface ModelSlotData {
  is_active?: boolean
  active_task?: string
  started_at?: number
  last_response?: ModelLastResponse
}

export interface ModelInfo {
  name: string
  short_name: string
  role?: string
  description?: string
  loaded: boolean
  status: 'ready' | 'sleeping' | 'not_loaded' | 'offline'
  latency_sec?: number
  speed_tok_s?: number
  checked_at?: string
  system_info?: ModelSystemInfo
}

export interface LlmActivity {
  is_active: boolean
  active_model?: string
  active_model_type?: 'text' | 'vision' | string
  active_task?: string
  active_started_at?: number
  total_tokens?: number
  prompt_tokens?: number
  completion_tokens?: number
  total_requests?: number
  total_questions?: number
  last_request?: ModelLastResponse
  models?: {
    text?: ModelSlotData
    vision?: ModelSlotData
  }
  models_stats?: {
    text?: { requests: number; tokens: number; last_speed: number }
    vision?: { requests: number; tokens: number; last_speed: number }
  }
}

export interface LlmDetailedStatus {
  server_online: boolean
  bionic_online?: boolean
  is_unified?: boolean
  server_url: string
  ready: boolean
  both_ready: boolean
  loaded_models_count: number
  models: {
    text: ModelInfo
    vision: ModelInfo
  }
  activity?: LlmActivity
}

export interface LlmCheckStage {
  stage: 'server' | 'loading' | 'prompting' | 'done'
  label: string
  target?: 'text' | 'vision'
}

interface LlmStatusWidgetProps {
  status: LlmDetailedStatus | null
  activity: LlmActivity | null
  onRefresh: (deep?: boolean, target?: 'text' | 'vision') => Promise<void>
  isChecking: boolean
  checkStage?: LlmCheckStage | null
}

// Отрисовка статусной точки:
// - Если активна (инференс) -> МОРГАЕТ (animate-ping + pulse)
// - Если готова -> статичный белый
function formatTaskName(task: string): string {
  if (!task) return ''
  if (task === 'vacancy_matching') return 'Оценка соответствия'
  if (task === 'universal_react_step') return 'Веб-агент форм'
  if (task === 'ats_page_analysis') return 'Анализ страницы сайта'
  if (task === 'modal_action_analysis') return 'Анализ модального окна'
  if (task === 'web_next_step_analysis') return 'Поиск следующего шага'
  if (task === 'ats_failure_diagnosis') return 'Диагностика сбоя на сайте'
  if (task === 'form_semantic_audit') return 'Аудит полей формы'
  if (task === 'form_visual_audit') return 'Визуальный аудит формы'
  if (task === 'overlay_vision_audit') return 'Поиск оверлеев (Vision)'
  if (task === 'stuck_agent_vision_advice') return 'Визуальная подсказка'
  if (task === 'ats_playbook_distill') return 'Сохранение опыта сайта'
  if (task === 'pick_checkbox_options') return 'Выбор опций анкеты'
  if (task === 'auto_learn_qa') return 'Обучение базы Q&A'
  if (task === 'auth_state_verification') return 'Проверка авторизации'
  if (task === 'verify_page_blocked_vision' || task === 'solve_captcha_ocr') return 'Проверка/решение капчи'
  if (task === 'telegram_batch_triage') return 'Фильтрация постов Telegram'
  if (task === 'analyze_tg_chat') return 'Анализ чата Telegram'
  if (task === 'error_incident_clustering') return 'Кластеризация ошибок'
  if (task === 'select_modal_button' || task === 'select_job_apply_button') return 'Выбор кнопки отклика'
  if (task === 'extract_contacts') return 'Поиск контактов'
  if (task === 'visual_proof_audit') return 'Визуальный аудит'
  if (task === 'text_proof_audit') return 'Веб-аудит'
  if (task === 'hh_chat_analysis') return 'Анализ диалога'
  if (task === 'hh_chat_option_match') return 'Подбор кнопки ответа'
  if (task === 'generate_followup_reminder') return 'Follow-up напоминание'
  if (task.startsWith('answer_screening')) return 'Ответ на опрос'
  return task
}

// - Если не готова -> серый
const renderStatusDot = (isReady: boolean, isActive: boolean, onWhiteBg: boolean = false) => {
  if (isActive) {
    return (
      <span className="relative flex h-2 w-2 shrink-0">
        <span
          className={`animate-ping absolute inline-flex h-full w-full rounded-full opacity-80 ${
            onWhiteBg ? 'bg-neutral-950' : 'bg-white'
          }`}
        />
        <span
          className={`relative inline-flex rounded-full h-2 w-2 ${
            onWhiteBg
              ? 'bg-neutral-950'
              : 'bg-white shadow-[0_0_8px_rgba(255,255,255,0.95)] animate-pulse'
          }`}
        />
      </span>
    )
  }
  if (onWhiteBg) {
    return (
      <span
        className={`h-2 w-2 rounded-full inline-block shrink-0 ${
          isReady ? 'bg-neutral-950' : 'bg-neutral-300'
        }`}
      />
    )
  }
  return (
    <span
      className={`h-2 w-2 rounded-full inline-block shrink-0 ${
        isReady ? 'bg-white' : 'bg-neutral-600'
      }`}
    />
  )
}

const CHECK_STEPS: Array<{ key: 'server' | 'loading' | 'prompting'; title: string }> = [
  { key: 'server', title: 'Сервер Bionic' },
  { key: 'loading', title: 'Модель в памяти' },
  { key: 'prompting', title: 'Тест промпта' }
]

interface SingleModelCardProps {
  type: 'text' | 'vision'
  modelInfo?: ModelInfo
  serverOnline: boolean
  bionicOnline: boolean
  isUnified: boolean
  modelSlot?: ModelSlotData
  globalActive: boolean
  globalActiveModel?: string
  globalActiveModelType?: string
  globalActiveTask?: string
  requestCount: number
  onRefresh: (deep?: boolean, target?: 'text' | 'vision') => Promise<void>
  isChecking: boolean
  checkStage?: LlmCheckStage | null
}

const SingleModelCard: React.FC<SingleModelCardProps> = ({
  type,
  modelInfo,
  serverOnline,
  bionicOnline,
  isUnified,
  modelSlot,
  globalActive,
  globalActiveModel,
  globalActiveModelType,
  globalActiveTask,
  requestCount,
  onRefresh,
  isChecking,
  checkStage
}) => {
  const [isOpen, setIsOpen] = useState(false)
  const [isTesting, setIsTesting] = useState(false)
  const containerRef = useRef<HTMLDivElement>(null)

  // Определяем, задействована ли именно эта нейросеть прямо сейчас
  const isTargetOfGlobal = Boolean(
    globalActive &&
      (globalActiveModelType
        ? globalActiveModelType === type
        : type === 'vision'
          ? globalActiveModel?.toLowerCase().includes('vl') || globalActiveModel?.toLowerCase().includes('vision') || globalActiveModel?.toLowerCase().includes('ocr')
          : !globalActiveModel?.toLowerCase().includes('vl') && !globalActiveModel?.toLowerCase().includes('vision') && !globalActiveModel?.toLowerCase().includes('ocr'))
  )
  const isActive = Boolean(modelSlot?.is_active || isTargetOfGlobal)
  const isCardChecking = Boolean(
    (isChecking || isTesting) &&
      (checkStage ? isUnified || !checkStage.target || checkStage.target === type : isTesting)
  )
  const isAnimating = isActive || isCardChecking

  const isLoaded = Boolean(modelInfo?.loaded)
  const isReady = Boolean(serverOnline && isLoaded)

  // Задача инференса в реальном времени
  const rawCurrentTask =
    modelSlot?.active_task ||
    (isActive ? globalActiveTask : '') ||
    (type === 'vision' ? 'Аудит экрана' : 'Генерация ответа')
  const currentTask = formatTaskName(rawCurrentTask)

  // Метрики последнего ответа LM Studio или свежего теста именно для этой нейросети
  const lastResp = modelSlot?.last_response
  const hasFreshTest = Boolean(modelInfo?.latency_sec && modelInfo.latency_sec > 0)
  const speed = modelInfo?.speed_tok_s || lastResp?.speed_tok_s || 0
  const elapsed = modelInfo?.latency_sec || lastResp?.elapsed_sec || 0
  const sys = modelInfo?.system_info
  const metaSummary = [
    sys?.size && sys.size !== '—' ? sys.size : null,
    sys?.context && sys.context !== '—' ? `ctx ${sys.context}` : null
  ]
    .filter(Boolean)
    .join(' · ')

  const statusLabel = isCardChecking
    ? 'ПРОВЕРКА'
    : isActive
      ? 'РАБОТАЕТ'
      : isReady
        ? 'ГОТОВА'
        : isLoaded && !serverOnline
          ? 'В ПАМЯТИ (СПИТ)'
          : bionicOnline
            ? 'НЕ ЗАГРУЖЕНА'
            : 'ОФЛАЙН'

  const currentStageIdx = checkStage
    ? CHECK_STEPS.findIndex((s) => s.key === checkStage.stage)
    : -1

  useEffect(() => {
    const handleOutsideClick = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setIsOpen(false)
      }
    }
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setIsOpen(false)
    }

    if (isOpen) {
      document.addEventListener('mousedown', handleOutsideClick)
      document.addEventListener('keydown', handleKeyDown)
    }
    return () => {
      document.removeEventListener('mousedown', handleOutsideClick)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [isOpen])

  const handleVerify = async () => {
    if (isTesting || isChecking) return
    setIsTesting(true)
    try {
      await onRefresh(true, type)
    } finally {
      setIsTesting(false)
    }
  }

  const icon =
    type === 'text' ? (
      <Cpu
        className={`w-3.5 h-3.5 shrink-0 origin-center transition-all ${
          isAnimating
            ? 'animate-cpu-pulse text-white drop-shadow-[0_0_6px_rgba(255,255,255,0.7)]'
            : isOpen
              ? 'text-neutral-950'
              : 'text-neutral-400'
        }`}
      />
    ) : (
      <Eye
        className={`w-3.5 h-3.5 shrink-0 origin-center transition-all ${
          isAnimating
            ? 'animate-eye-blink text-white drop-shadow-[0_0_6px_rgba(255,255,255,0.7)]'
            : isOpen
              ? 'text-neutral-950'
              : 'text-neutral-400'
        }`}
      />
    )

  const displayedTask = hasFreshTest
    ? 'Тест промпта'
    : lastResp?.task
      ? formatTaskName(lastResp.task)
      : ''
  const displayedTimestamp = hasFreshTest
    ? modelInfo?.checked_at || lastResp?.timestamp
    : lastResp?.timestamp

  return (
    <div
      className={`relative w-[210px] shrink-0 ${isOpen ? 'shadow-2xl z-50' : ''}`}
      ref={containerRef}
    >
      {/* Плашка нейросети: иконка + название + кол-во операций */}
      <button
        type="button"
        onClick={() => setIsOpen((prev) => !prev)}
        className={`w-full h-8 flex items-center justify-between gap-2 px-3 text-xs font-mono font-semibold rounded-none cursor-pointer select-none transition-colors ${
          isOpen
            ? 'bg-white text-neutral-950'
            : isAnimating
              ? 'bg-neutral-900 text-white'
              : 'bg-neutral-900 text-neutral-300 hover:bg-neutral-800'
        }`}
        title={`${modelInfo?.name || (type === 'text' ? 'Текстовая нейросеть' : 'Зрительная нейросеть')}: ${requestCount} операций обработано`}
      >
        <div className="flex items-center gap-2 min-w-0">
          {/* Иконка с индивидуальной анимацией */}
          <div className="shrink-0 flex items-center justify-center">
            {icon}
          </div>

          {/* Название нейросети */}
          <span className="font-bold tracking-tight truncate">
            {modelInfo?.short_name || (type === 'text' ? 'Gemma 4' : 'Vision')}
          </span>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {/* Разделитель */}
          <span className={`text-[10px] ${isOpen ? 'text-neutral-400' : 'text-neutral-600'}`}>
            •
          </span>

          {/* Количество выполненных операций */}
          <span
            className={`font-mono text-[11px] whitespace-nowrap ${
              isOpen
                ? 'text-neutral-800 font-bold'
                : isAnimating
                  ? 'text-white font-bold'
                  : 'text-neutral-400'
            }`}
          >
            {requestCount}
          </span>
        </div>
      </button>

      {/* Выпадающее меню: по ширине ровно по плашке (w-full) */}
      <div
        className={`absolute top-full left-0 w-full mt-0 bg-white text-neutral-950 p-2.5 z-50 text-[10px] font-mono rounded-none shadow-2xl transition-[opacity,transform] duration-150 ease-out ${
          isOpen
            ? 'opacity-100 translate-y-0 pointer-events-auto'
            : 'opacity-0 -translate-y-1 pointer-events-none'
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Заголовок модели */}
        <div className="pb-1.5 border-b border-neutral-100">
          <div className="flex items-center justify-between gap-1.5">
            <span className="text-neutral-700 font-semibold text-[9px] truncate">
              {statusLabel}
            </span>
            {renderStatusDot(isReady, isAnimating, true)}
          </div>
          <div className="text-[10px] text-neutral-500 font-mono truncate pt-0.5" title={modelInfo?.name}>
            {modelInfo?.name || 'Модель не задана'}
          </div>
          {isLoaded && metaSummary ? (
            <div className="text-[9px] text-neutral-400 truncate pt-0.5" title={metaSummary}>
              {metaSummary}
            </div>
          ) : null}
        </div>

        {/* Стадии синхронной проверки / Текущая задача / Лаконичная телеметрия */}
        <div className="py-1.5 space-y-1 text-[10px]">
          {isCardChecking ? (
            <div className="space-y-1 py-0.5">
              {CHECK_STEPS.map((step, idx) => {
                const isDone = currentStageIdx > idx
                const isCurrent = currentStageIdx === idx || (currentStageIdx === -1 && idx === 0)
                return (
                  <div key={step.key} className="flex items-center justify-between gap-1.5">
                    <span
                      className={`truncate ${
                        isCurrent
                          ? 'text-neutral-950 font-bold'
                          : isDone
                            ? 'text-neutral-600'
                            : 'text-neutral-300'
                      }`}
                    >
                      {isCurrent && checkStage?.label ? checkStage.label : step.title}
                    </span>
                    <span className="shrink-0 text-[9px] font-bold">
                      {isDone ? (
                        <span className="text-neutral-950">✓</span>
                      ) : isCurrent ? (
                        <span className="inline-block w-1.5 h-1.5 rounded-full bg-neutral-950 animate-pulse" />
                      ) : (
                        <span className="text-neutral-300">·</span>
                      )}
                    </span>
                  </div>
                )
              })}
            </div>
          ) : isActive ? (
            <div className="flex items-center gap-1.5 py-1 text-neutral-950 font-semibold bg-neutral-100 px-2">
              <Zap className="w-3 h-3 fill-neutral-950 animate-pulse shrink-0" />
              <span className="truncate" title={currentTask}>{currentTask}</span>
            </div>
          ) : speed > 0 ? (
            <>
              {displayedTask ? (
                <div className="flex justify-between gap-2">
                  <span className="text-neutral-500 shrink-0">Задача:</span>
                  <span className="text-neutral-950 font-semibold truncate text-right" title={displayedTask}>
                    {displayedTask}
                  </span>
                </div>
              ) : null}
              <div className="flex justify-between gap-2">
                <span className="text-neutral-500 shrink-0">Отклик:</span>
                <span className="text-neutral-950 font-bold truncate">
                  {speed} т/с · {elapsed} с
                </span>
              </div>
              {!hasFreshTest && lastResp?.tokens ? (
                <div
                  className="flex justify-between gap-2"
                  title={
                    lastResp.prompt_tokens || lastResp.completion_tokens
                      ? `Вход: ${lastResp.prompt_tokens}, Выход: ${lastResp.completion_tokens}`
                      : undefined
                  }
                >
                  <span className="text-neutral-500 shrink-0">Токены:</span>
                  <span className="text-neutral-950 font-bold truncate">
                    {lastResp.tokens}
                  </span>
                </div>
              ) : null}
              {displayedTimestamp ? (
                <div className="flex justify-between gap-2 text-[9px] text-neutral-400 pt-0.5">
                  <span className="shrink-0">Обновлено:</span>
                  <span className="truncate">{displayedTimestamp}</span>
                </div>
              ) : null}
            </>
          ) : (
            <div className="text-[10px] text-neutral-400 py-0.5 truncate">
              {isLoaded && !serverOnline
                ? 'В памяти Bionic (API спит)'
                : !bionicOnline
                  ? 'Bionic / LM Studio не запущен'
                  : !isLoaded
                    ? 'Модель не загружена'
                    : 'Ожидает запрос'}
            </div>
          )}
        </div>

        {/* Единая кнопка проверки: запускает API/модель в Bionic и выполняет тест промпта */}
        <div className="pt-1.5 border-t border-neutral-100">
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation()
              handleVerify()
            }}
            disabled={isChecking || isTesting}
            title="Синхронная проверка Bionic / LM Studio: сервер, загрузка модели и тест промпта"
            className="w-full h-7 flex items-center justify-center bg-neutral-900 hover:bg-neutral-800 text-white transition-colors text-[10px] font-bold text-center rounded-none disabled:opacity-50 select-none cursor-pointer px-2"
          >
            <span className="truncate">
              {isCardChecking ? (checkStage?.label || 'Проверка...') : 'Проверить'}
            </span>
          </button>
        </div>
      </div>
    </div>
  )
}

export const LlmStatusWidget: React.FC<LlmStatusWidgetProps> = ({
  status,
  activity,
  onRefresh,
  isChecking,
  checkStage
}) => {
  const textModel = status?.models?.text
  const visionModel = status?.models?.vision
  const serverOnline = Boolean(status?.server_online)
  const bionicOnline = Boolean(status?.bionic_online ?? status?.server_online)
  const isUnified = Boolean(
    status?.is_unified ||
      (textModel?.name && visionModel?.name && textModel.name === visionModel.name)
  )

  const textSlot = activity?.models?.text
  const visionSlot = activity?.models?.vision

  const textRequests =
    activity?.models_stats?.text?.requests ??
    (activity?.total_requests || 0)
  const visionRequests =
    activity?.models_stats?.vision?.requests ?? 0

  return (
    <div className="flex items-center gap-2 flex-nowrap shrink-0">
      {/* Плашка Текстовой модели (Text LLM) */}
      <SingleModelCard
        type="text"
        modelInfo={textModel}
        serverOnline={serverOnline}
        bionicOnline={bionicOnline}
        isUnified={isUnified}
        modelSlot={textSlot}
        globalActive={Boolean(activity?.is_active)}
        globalActiveModel={activity?.active_model}
        globalActiveModelType={activity?.active_model_type}
        globalActiveTask={activity?.active_task}
        requestCount={textRequests}
        onRefresh={onRefresh}
        isChecking={isChecking}
        checkStage={checkStage}
      />

      {/* Плашка Мультимодальной модели (Vision VLM) */}
      <SingleModelCard
        type="vision"
        modelInfo={visionModel}
        serverOnline={serverOnline}
        bionicOnline={bionicOnline}
        isUnified={isUnified}
        modelSlot={visionSlot}
        globalActive={Boolean(activity?.is_active)}
        globalActiveModel={activity?.active_model}
        globalActiveModelType={activity?.active_model_type}
        globalActiveTask={activity?.active_task}
        requestCount={visionRequests}
        onRefresh={onRefresh}
        isChecking={isChecking}
        checkStage={checkStage}
      />
    </div>
  )
}
