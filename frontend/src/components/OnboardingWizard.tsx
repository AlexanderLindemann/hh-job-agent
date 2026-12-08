import React, { useState, useEffect, useCallback, useRef } from 'react'
import {
  Server,
  Cpu,
  FileText,
  CheckCircle2,
  RefreshCw,
  KeyRound,
  Terminal,
  Copy,
  Check,
  ExternalLink,
  Eye,
  EyeOff,
  Download,
  Upload,
  ArrowRight,
  X
} from 'lucide-react'
import {
  type BridgeHealthResult,
  type BridgeProbeState,
  DEFAULT_LOCAL_API_BASE,
  apiFetch,
  getApiBase,
  getBridgeToken,
  readNdjsonStream,
  setBridgeToken,
  setCustomApiBase
} from '@/lib/api'

export interface OnboardingStatusPayload {
  needs_onboarding: boolean
  step1_bridge_ready: boolean
  step2_llm_ready: boolean
  step2_config?: {
    lm_studio_url?: string
    model_name?: string
    vision_model?: string
    is_multimodal?: boolean
  }
  step3_resumes?: {
    has_ru?: boolean
    has_en?: boolean
    ru_file?: string
    en_file?: string
    qa_count?: number
    needs_review_count?: number
    search_queries?: string[]
    target_query?: string
    city?: string
    only_remote?: boolean
    min_salary?: number | null
  }
}

interface DiscoveredModel {
  provider_id: string
  provider_name: string
  base_url: string
  model_id: string
  short_name: string
  is_multimodal: boolean
  loaded: boolean
}

interface ScanLlmResponse {
  os: string
  system_ram_gb: number
  providers: Array<{ id: string; name: string; installed: boolean; online: boolean; base_url: string }>
  models: DiscoveredModel[]
  recommended_model: DiscoveredModel | null
  recommended_ollama_model: string
  ollama_installed: boolean
}

interface OnboardingWizardProps {
  bridgeState: BridgeProbeState
  bridgeError?: string | null
  onboardingStatus: OnboardingStatusPayload | null
  isManualOpen?: boolean
  initialStep?: 1 | 2 | 3
  onRetryBridge: (customBase?: string, token?: string) => Promise<BridgeHealthResult>
  onRefreshOnboarding: () => Promise<OnboardingStatusPayload | null>
  onOpenQaView: () => void
  onClose?: () => void
}

function detectBrowserOs(): 'macOS' | 'Windows' | 'Linux' {
  if (typeof navigator === 'undefined') return 'macOS'
  const ua = navigator.userAgent.toLowerCase()
  if (ua.includes('win')) return 'Windows'
  if (ua.includes('linux')) return 'Linux'
  return 'macOS'
}

function arrayBufferToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer)
  let binary = ''
  const chunkSize = 0x8000
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize))
  }
  return btoa(binary)
}

export const OnboardingWizard: React.FC<OnboardingWizardProps> = ({
  bridgeState,
  bridgeError,
  onboardingStatus,
  isManualOpen = false,
  initialStep,
  onRetryBridge,
  onRefreshOnboarding,
  onOpenQaView,
  onClose
}) => {
  const [activeStep, setActiveStep] = useState<1 | 2 | 3>(() => {
    if (bridgeState !== 'online') return 1
    if (initialStep) return initialStep
    if (!onboardingStatus?.step2_llm_ready) return 2
    return 3
  })

  // Step 1: Bridge connection state
  const [apiBaseInput, setApiBaseInput] = useState(() => getApiBase() || DEFAULT_LOCAL_API_BASE)
  const [tokenInput, setTokenInput] = useState(() => getBridgeToken())
  const [showToken, setShowToken] = useState(false)
  const [showManualTokenBox, setShowManualTokenBox] = useState(bridgeState === 'auth_required')
  const [isConnectingBridge, setIsConnectingBridge] = useState(false)
  const [bridgeFeedback, setBridgeFeedback] = useState<string | null>(null)
  const [copiedCmd, setCopiedCmd] = useState(false)

  // Step 2: LLM Scan & Install state
  const [scanData, setScanData] = useState<ScanLlmResponse | null>(null)
  const [isScanningLlm, setIsScanningLlm] = useState(false)
  const [selectedModelKey, setSelectedModelKey] = useState<string>('')
  const [isSettingUpLlm, setIsSettingUpLlm] = useState(false)
  const [llmSetupLabel, setLlmSetupLabel] = useState<string | null>(null)
  const [llmSetupError, setLlmSetupError] = useState<string | null>(null)

  // Step 3: Resume Upload + Live Logs + Search Queries
  const [isProcessingRu, setIsProcessingRu] = useState(false)
  const [isProcessingEn, setIsProcessingEn] = useState(false)
  const [resumeStageLabel, setResumeStageLabel] = useState<string | null>(null)
  const [resumeError, setResumeError] = useState<string | null>(null)
  const [resumeLogs, setResumeLogs] = useState<string[]>([])
  const resumeLogsEndRef = useRef<HTMLDivElement>(null)
  const [ruDoneInfo, setRuDoneInfo] = useState<{
    filename?: string
    title?: string
    qaAdded?: number
    qaTotal?: number
    needsReview?: number
  } | null>(null)
  const [enDoneInfo, setEnDoneInfo] = useState<{
    filename?: string
    title?: string
    qaAdded?: number
    qaTotal?: number
    needsReview?: number
  } | null>(null)

  const [queriesInput, setQueriesInput] = useState('')
  const [cityInput, setCityInput] = useState('')
  const [onlyRemote, setOnlyRemote] = useState(false)
  const [isSavingSearch, setIsSavingSearch] = useState(false)

  const osName = detectBrowserOs()
  const installOrigin =
    typeof window !== 'undefined' && window.location.origin.startsWith('http')
      ? window.location.origin
      : 'https://hh-job-agent.vercel.app'
  const installCommand =
    osName === 'Windows'
      ? `irm ${installOrigin}/install/install.ps1 | iex`
      : `curl -fsSL ${installOrigin}/install/install.sh | bash`
  const installFileHref =
    osName === 'Windows'
      ? '/install/install.ps1'
      : osName === 'macOS'
        ? '/install/install-mac.command'
        : '/install/install.sh'
  const installFileName =
    osName === 'Windows'
      ? 'install-hh-agent.ps1'
      : osName === 'macOS'
        ? 'install-hh-agent.command'
        : 'install-hh-agent.sh'

  useEffect(() => {
    resumeLogsEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [resumeLogs])

  useEffect(() => {
    if (bridgeState !== 'online') {
      setActiveStep(1)
      if (bridgeState === 'auth_required') {
        setShowManualTokenBox(true)
      }
      return
    }
    if (!isManualOpen && onboardingStatus) {
      if (!onboardingStatus.step2_llm_ready) {
        setActiveStep(2)
      } else if (!onboardingStatus.step3_resumes?.has_ru && !onboardingStatus.step3_resumes?.has_en) {
        setActiveStep(3)
      }
    }
  }, [bridgeState, onboardingStatus, isManualOpen])

  useEffect(() => {
    const r = onboardingStatus?.step3_resumes
    if (!r) return
    if (r.search_queries && r.search_queries.length > 0 && !queriesInput) {
      setQueriesInput(r.search_queries.join(', '))
    }
    if (r.city && !cityInput) {
      setCityInput(r.city)
    }
    if (typeof r.only_remote === 'boolean') {
      setOnlyRemote(r.only_remote)
    }
  }, [onboardingStatus, queriesInput, cityInput])

  const runLlmScan = useCallback(async () => {
    if (bridgeState !== 'online') return
    setIsScanningLlm(true)
    setLlmSetupError(null)
    try {
      const res = await apiFetch('/api/onboarding/scan_llm')
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const data: ScanLlmResponse = await res.json()
      setScanData(data)
      if (data.recommended_model) {
        setSelectedModelKey(`${data.recommended_model.base_url}||${data.recommended_model.model_id}`)
      }
    } catch (err) {
      setLlmSetupError(`Не удалось просканировать локальные нейросети: ${err instanceof Error ? err.message : String(err)}`)
    } finally {
      setIsScanningLlm(false)
    }
  }, [bridgeState])

  useEffect(() => {
    if (bridgeState === 'online' && activeStep === 2 && !scanData && !isScanningLlm) {
      runLlmScan()
    }
  }, [bridgeState, activeStep, scanData, isScanningLlm, runLlmScan])

  const handleBridgeConnect = async (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    if (isConnectingBridge) return
    setIsConnectingBridge(true)
    setBridgeFeedback(null)
    try {
      const cleanedBase = apiBaseInput.trim()
      const cleanedToken = tokenInput.trim()
      setCustomApiBase(cleanedBase)
      setBridgeToken(cleanedToken)
      const res = await onRetryBridge(cleanedBase, cleanedToken)
      if (res.state === 'auth_required') {
        setShowManualTokenBox(true)
        setBridgeFeedback(
          cleanedToken
            ? 'Сервер отклонил токен (401). Проверьте токен из окна терминала или .bridge_token.'
            : 'Для подключения к локальному агенту введите Bridge Token.'
        )
      } else if (res.state === 'offline') {
        setBridgeFeedback(
          `Локальный сервер не отвечает на ${cleanedBase || DEFAULT_LOCAL_API_BASE}${res.error ? ` (${res.error})` : ''}`
        )
      } else {
        const status = await onRefreshOnboarding()
        setActiveStep(status?.step2_llm_ready ? 3 : 2)
      }
    } finally {
      setIsConnectingBridge(false)
    }
  }

  const handleCopyCommand = async () => {
    try {
      await navigator.clipboard.writeText(installCommand)
      setCopiedCmd(true)
      setTimeout(() => setCopiedCmd(false), 1800)
    } catch {
      // ignore
    }
  }

  const handleSetupLlm = async (mode: 'connect' | 'install_ollama') => {
    if (isSettingUpLlm) return
    setIsSettingUpLlm(true)
    setLlmSetupError(null)
    setLlmSetupLabel(mode === 'install_ollama' ? 'Подготовка установки Ollama...' : 'Подключение к нейросети...')

    let baseUrl = ''
    let modelName = ''
    if (mode === 'connect') {
      const [u, m] = selectedModelKey.split('||')
      baseUrl = u || ''
      modelName = m || ''
    } else {
      modelName = scanData?.recommended_ollama_model || 'qwen2.5vl:7b'
    }

    try {
      const res = await apiFetch('/api/onboarding/setup_llm', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode, base_url: baseUrl, model_name: modelName })
      })
      let finishedOk = false
      await readNdjsonStream<{ type: string; label?: string; message?: string }>(res, (evt) => {
        if (evt.type === 'stage' && evt.label) {
          setLlmSetupLabel(evt.label)
        } else if (evt.type === 'error') {
          setLlmSetupError(evt.message || 'Ошибка настройки нейросети')
        } else if (evt.type === 'result') {
          finishedOk = true
        }
      })
      if (finishedOk) {
        await onRefreshOnboarding()
        setActiveStep(3)
      }
    } catch (err) {
      setLlmSetupError(err instanceof Error ? err.message : String(err))
    } finally {
      setIsSettingUpLlm(false)
      setLlmSetupLabel(null)
    }
  }

  const appendResumeLog = (line: string) => {
    const ts = new Date().toLocaleTimeString('ru-RU', { hour12: false })
    setResumeLogs((prev) => [...prev, `[${ts}] ${line}`])
  }

  const submitResumeUpload = async (lang: 'ru' | 'en', file: File) => {
    const setBusy = lang === 'ru' ? setIsProcessingRu : setIsProcessingEn
    setBusy(true)
    setResumeError(null)
    setResumeStageLabel(`Загрузка ${lang.toUpperCase()}-резюме (${file.name})...`)
    appendResumeLog(`Загрузка ${lang.toUpperCase()}-файла: ${file.name} (${Math.round(file.size / 1024)} KB)...`)

    try {
      const buf = await file.arrayBuffer()
      const contentBase64 = arrayBufferToBase64(buf)

      const res = await apiFetch('/api/onboarding/upload_resume', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          lang,
          filename: file.name,
          content_base64: contentBase64,
          raw_text: ''
        })
      })

      await readNdjsonStream<{
        type: string
        label?: string
        text?: string
        message?: string
        data?: {
          resume_title?: string
          search_queries?: string[]
          city?: string
          only_remote?: boolean
          qa_added?: number
          qa_total?: number
          needs_review_count?: number
        }
      }>(res, (evt) => {
        if (evt.type === 'stage' && evt.label) {
          setResumeStageLabel(evt.label)
        } else if (evt.type === 'log' && evt.text) {
          appendResumeLog(evt.text)
        } else if (evt.type === 'error') {
          const errText = evt.message || 'Ошибка обработки резюме'
          setResumeError(errText)
          appendResumeLog(`ОШИБКА: ${errText}`)
        } else if (evt.type === 'result' && evt.data) {
          const info = {
            filename: file.name,
            title: evt.data.resume_title,
            qaAdded: evt.data.qa_added,
            qaTotal: evt.data.qa_total,
            needsReview: evt.data.needs_review_count
          }
          if (lang === 'ru') setRuDoneInfo(info)
          else setEnDoneInfo(info)

          if (evt.data.search_queries && evt.data.search_queries.length > 0) {
            setQueriesInput(evt.data.search_queries.join(', '))
          }
          if (evt.data.city) setCityInput(evt.data.city)
          if (typeof evt.data.only_remote === 'boolean') setOnlyRemote(evt.data.only_remote)
        }
      })

      await onRefreshOnboarding()
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setResumeError(msg)
      appendResumeLog(`ОШИБКА: ${msg}`)
    } finally {
      setBusy(false)
      setResumeStageLabel(null)
    }
  }

  const handleFinishToQa = async (openQaTab: boolean) => {
    setIsSavingSearch(true)
    try {
      const parsedQueries = queriesInput
        .split(',')
        .map((q) => q.trim())
        .filter(Boolean)
      if (parsedQueries.length > 0 || cityInput.trim()) {
        await apiFetch('/api/onboarding/search_settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            search_queries: parsedQueries,
            target_query: parsedQueries[0] || '',
            city: cityInput.trim(),
            only_remote: onlyRemote
          })
        })
      }
      await onRefreshOnboarding()
      if (openQaTab) {
        onOpenQaView()
      } else {
        onClose?.()
      }
    } finally {
      setIsSavingSearch(false)
    }
  }

  const step1Done = bridgeState === 'online'
  const step2Done = Boolean(onboardingStatus?.step2_llm_ready)
  const step3HasResume = Boolean(
    ruDoneInfo || enDoneInfo || onboardingStatus?.step3_resumes?.has_ru || onboardingStatus?.step3_resumes?.has_en
  )
  const canClose = step1Done && (isManualOpen || (step2Done && step3HasResume))

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-neutral-950/95 backdrop-blur-sm p-4 overflow-y-auto">
      <div className="w-full max-w-2xl bg-neutral-900 border border-neutral-800 shadow-2xl p-6 space-y-5 font-sans my-auto">
        {/* Header + Close (when configured) */}
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="text-sm font-bold uppercase tracking-wider text-white">
              Первичная настройка Job Agent
            </h2>
            <p className="text-xs text-neutral-400 mt-0.5">
              Все браузеры, база SQLite и нейросеть работают локально на вашем компьютере ({osName}).
            </p>
          </div>
          {canClose && onClose && (
            <button
              type="button"
              onClick={onClose}
              className="p-1 text-neutral-400 hover:text-white transition-colors cursor-pointer"
              title="Закрыть мастер"
            >
              <X className="w-4 h-4" />
            </button>
          )}
        </div>

        {/* 3-Step Bar */}
        <div className="grid grid-cols-3 gap-2">
          {[
            { num: 1 as const, label: 'Локальный агент', done: step1Done, icon: Server },
            { num: 2 as const, label: 'Нейросеть', done: step2Done, icon: Cpu },
            { num: 3 as const, label: 'Резюме и Q&A', done: step3HasResume, icon: FileText }
          ].map((s) => {
            const Icon = s.icon
            const isActive = activeStep === s.num
            const canClick = s.num === 1 || (s.num === 2 && step1Done) || (s.num === 3 && step1Done && step2Done)
            return (
              <button
                key={s.num}
                type="button"
                disabled={!canClick}
                onClick={() => canClick && setActiveStep(s.num)}
                className={`p-2.5 border text-left transition-colors flex items-center gap-2 ${
                  isActive
                    ? 'bg-neutral-950 border-white text-white'
                    : s.done
                      ? 'bg-neutral-950/60 border-emerald-800/70 text-emerald-300 hover:border-emerald-600'
                      : 'bg-neutral-950/30 border-neutral-800 text-neutral-500'
                } ${canClick ? 'cursor-pointer' : 'cursor-not-allowed opacity-60'}`}
              >
                {s.done ? (
                  <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
                ) : (
                  <Icon className="w-4 h-4 shrink-0" />
                )}
                <div className="min-w-0">
                  <div className="text-[10px] font-mono uppercase text-neutral-400">Шаг {s.num}</div>
                  <div className="text-xs font-semibold truncate">{s.label}</div>
                </div>
              </button>
            )
          })}
        </div>

        {/* STEP 1: LOCAL BRIDGE */}
        {activeStep === 1 && (
          <div className="space-y-4">
            <div className="bg-neutral-950 border border-neutral-800 p-4 space-y-3">
              <div className="flex items-start gap-3">
                {bridgeState === 'auth_required' ? (
                  <KeyRound className="w-5 h-5 text-amber-400 shrink-0 mt-0.5" />
                ) : step1Done ? (
                  <CheckCircle2 className="w-5 h-5 text-emerald-400 shrink-0 mt-0.5" />
                ) : (
                  <Server className="w-5 h-5 text-neutral-300 shrink-0 mt-0.5" />
                )}
                <div className="text-xs text-neutral-300 space-y-1">
                  <div className="font-bold text-white uppercase tracking-wider">
                    {step1Done
                      ? 'Локальный агент подключён, базы инициализированы'
                      : bridgeState === 'auth_required'
                        ? 'Локальный агент найден — требуется ключ подключения'
                        : `Подключите локальный агент (${osName})`}
                  </div>
                  <p className="text-neutral-400 leading-relaxed">
                    {step1Done
                      ? 'Связь с 127.0.0.1:8000 активна. Файлы job_agent.db, config.json и qa_answers.json готовы.'
                      : 'Запустите локальный агент на вашем компьютере — он поднимет сервер на 127.0.0.1:8000, создаст SQLite-базу и подключит браузер.'}
                  </p>
                </div>
              </div>

              {!step1Done && (
                <>
                  <div className="flex flex-wrap items-center gap-2 pt-1">
                    <a
                      href={installFileHref}
                      download={installFileName}
                      className="h-9 px-4 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider flex items-center gap-2 transition-colors"
                    >
                      <Download className="w-3.5 h-3.5" />
                      <span>Установить агент ({osName})</span>
                    </a>
                    <a
                      href="hhagent://start"
                      className="h-9 px-3.5 bg-neutral-800 hover:bg-neutral-700 text-neutral-100 text-xs font-semibold flex items-center gap-1.5 transition-colors"
                      title="Если агент уже установлен на этом компьютере"
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                      <span>Запустить установленный</span>
                    </a>
                    <button
                      type="button"
                      onClick={() => handleBridgeConnect()}
                      disabled={isConnectingBridge}
                      className="h-9 px-3.5 bg-neutral-800 hover:bg-neutral-700 text-neutral-100 text-xs font-semibold flex items-center gap-1.5 transition-colors cursor-pointer disabled:opacity-50"
                    >
                      <RefreshCw className={`w-3.5 h-3.5 ${isConnectingBridge ? 'animate-spin' : ''}`} />
                      <span>Проверить</span>
                    </button>
                  </div>

                  <div className="pt-2 space-y-1.5">
                    <div className="flex items-center justify-between gap-2 text-[11px] font-mono text-neutral-400">
                      <span className="flex items-center gap-1.5">
                        <Terminal className="w-3.5 h-3.5" />
                        <span>Либо одной командой (сам установит и откроет сайт с токеном):</span>
                      </span>
                      <button
                        type="button"
                        onClick={() => setShowManualTokenBox((v) => !v)}
                        className="text-neutral-400 hover:text-white underline cursor-pointer shrink-0"
                      >
                        {showManualTokenBox ? 'Скрыть токен' : 'Ввести токен вручную'}
                      </button>
                    </div>
                    <div className="flex items-center justify-between gap-2 bg-neutral-900 border border-neutral-800 px-3 py-2">
                      <code className="text-xs font-mono text-emerald-400 truncate select-all">
                        {installCommand}
                      </code>
                      <button
                        type="button"
                        onClick={handleCopyCommand}
                        className="p-1 text-neutral-400 hover:text-white cursor-pointer shrink-0"
                        title="Копировать команду"
                      >
                        {copiedCmd ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
                      </button>
                    </div>
                  </div>
                </>
              )}
            </div>

            {(showManualTokenBox || bridgeFeedback || (bridgeError && bridgeState === 'offline')) && !step1Done && (
              <form onSubmit={handleBridgeConnect} className="bg-neutral-950 border border-neutral-800 p-4 space-y-3">
                <div>
                  <label className="block text-[11px] font-mono uppercase tracking-wider text-neutral-400 mb-1">
                    Адрес локального сервера
                  </label>
                  <input
                    type="text"
                    value={apiBaseInput}
                    onChange={(e) => setApiBaseInput(e.target.value)}
                    placeholder={DEFAULT_LOCAL_API_BASE}
                    className="w-full h-9 px-3 bg-neutral-900 border border-neutral-800 focus:border-neutral-500 outline-none text-xs font-mono text-white"
                  />
                </div>
                <div>
                  <label className="block text-[11px] font-mono uppercase tracking-wider text-neutral-400 mb-1">
                    Bridge Token
                  </label>
                  <div className="relative">
                    <input
                      type={showToken ? 'text' : 'password'}
                      autoComplete="off"
                      value={tokenInput}
                      onChange={(e) => {
                        setTokenInput(e.target.value)
                        if (bridgeFeedback) setBridgeFeedback(null)
                      }}
                      placeholder="Вставьте токен из терминала или .bridge_token"
                      className="w-full h-9 pl-3 pr-9 bg-neutral-900 border border-neutral-800 focus:border-neutral-500 outline-none text-xs font-mono text-white"
                    />
                    <button
                      type="button"
                      onClick={() => setShowToken((v) => !v)}
                      className="absolute right-2 top-1/2 -translate-y-1/2 p-1 text-neutral-400 hover:text-white cursor-pointer"
                    >
                      {showToken ? <EyeOff className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
                    </button>
                  </div>
                </div>
                {(bridgeFeedback || bridgeError) && (
                  <div className="text-[11px] font-mono text-amber-300 bg-neutral-900 border border-amber-900/50 px-3 py-2 break-all">
                    {bridgeFeedback || `Статус: ${bridgeError}`}
                  </div>
                )}
                <button
                  type="submit"
                  disabled={isConnectingBridge}
                  className="h-9 px-4 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider flex items-center gap-2 cursor-pointer disabled:opacity-50"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${isConnectingBridge ? 'animate-spin' : ''}`} />
                  <span>Подключить</span>
                </button>
              </form>
            )}

            {step1Done && (
              <div className="flex justify-end">
                <button
                  type="button"
                  onClick={() => setActiveStep(2)}
                  className="h-9 px-4 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider flex items-center gap-2 cursor-pointer"
                >
                  <span>Далее: Нейросеть</span>
                  <ArrowRight className="w-3.5 h-3.5" />
                </button>
              </div>
            )}
          </div>
        )}

        {/* STEP 2: LOCAL LLM SCAN & AUTO-INSTALL */}
        {activeStep === 2 && (
          <div className="space-y-4">
            <div className="flex items-center justify-between gap-2 bg-neutral-950 border border-neutral-800 px-3.5 py-2.5">
              <div className="text-xs text-neutral-300 font-mono">
                Система: <span className="text-white font-bold">{osName}</span>
                {scanData && (
                  <span className="ml-3 text-neutral-400">
                    RAM: <span className="text-white font-bold">{scanData.system_ram_gb} GB</span>
                  </span>
                )}
              </div>
              <button
                type="button"
                onClick={runLlmScan}
                disabled={isScanningLlm || isSettingUpLlm}
                className="text-xs font-mono text-neutral-300 hover:text-white flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${isScanningLlm ? 'animate-spin' : ''}`} />
                <span>{isScanningLlm ? 'Сканирование...' : 'Пересканировать порты'}</span>
              </button>
            </div>

            {scanData && scanData.models.length > 0 ? (
              <div className="bg-neutral-950 border border-neutral-800 p-4 space-y-3">
                <div className="text-xs font-bold uppercase tracking-wider text-white">
                  Найденные локальные модели (приоритет: Vision + Text)
                </div>
                <div className="max-h-48 overflow-y-auto space-y-1.5 pr-1">
                  {scanData.models.map((m) => {
                    const key = `${m.base_url}||${m.model_id}`
                    const isSelected = selectedModelKey === key
                    return (
                      <label
                        key={key}
                        className={`flex items-center justify-between gap-2 p-2.5 border cursor-pointer transition-colors ${
                          isSelected
                            ? 'bg-neutral-900 border-white text-white'
                            : 'bg-neutral-950 border-neutral-800 text-neutral-300 hover:border-neutral-700'
                        }`}
                      >
                        <div className="flex items-center gap-2.5 min-w-0">
                          <input
                            type="radio"
                            name="llm_model_pick"
                            checked={isSelected}
                            onChange={() => setSelectedModelKey(key)}
                            className="accent-white"
                          />
                          <div className="min-w-0">
                            <div className="text-xs font-mono font-semibold truncate">{m.model_id}</div>
                            <div className="text-[11px] text-neutral-400 font-mono">
                              {m.provider_name} · {m.base_url}
                            </div>
                          </div>
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0">
                          {m.is_multimodal && (
                            <span className="px-1.5 py-0.5 text-[10px] font-mono uppercase bg-emerald-500/20 text-emerald-300 border border-emerald-500/40">
                              Vision + Text
                            </span>
                          )}
                          {m.loaded && (
                            <span className="px-1.5 py-0.5 text-[10px] font-mono uppercase bg-neutral-800 text-neutral-200">
                              Загружена
                            </span>
                          )}
                        </div>
                      </label>
                    )
                  })}
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                  <button
                    type="button"
                    onClick={() => handleSetupLlm('connect')}
                    disabled={isSettingUpLlm || !selectedModelKey}
                    className="h-9 px-4 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider flex items-center gap-2 cursor-pointer disabled:opacity-50"
                  >
                    <Cpu className="w-3.5 h-3.5" />
                    <span>Подключить выбранную модель</span>
                  </button>

                  {step2Done && (
                    <button
                      type="button"
                      onClick={() => setActiveStep(3)}
                      className="h-9 px-3.5 bg-neutral-800 hover:bg-neutral-700 text-neutral-100 text-xs font-semibold flex items-center gap-1.5 cursor-pointer"
                    >
                      <span>Далее к резюме</span>
                      <ArrowRight className="w-3.5 h-3.5" />
                    </button>
                  )}
                </div>
              </div>
            ) : (
              <div className="bg-neutral-950 border border-neutral-800 p-4 space-y-3">
                <div className="text-xs font-bold uppercase tracking-wider text-white">
                  Локальная нейросеть не найдена
                </div>
                <p className="text-xs text-neutral-400 leading-relaxed">
                  Мы автоматически установим <b>Ollama</b> и скачаем мультимодальную модель{' '}
                  <code className="text-emerald-300 font-mono">
                    {scanData?.recommended_ollama_model || 'qwen2.5vl:7b'}
                  </code>{' '}
                  (подходит под вашу RAM и умеет работать с текстом, капчами и скриншотами форм).
                </p>
                <button
                  type="button"
                  onClick={() => handleSetupLlm('install_ollama')}
                  disabled={isSettingUpLlm || isScanningLlm}
                  className="h-9 px-4 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider flex items-center gap-2 cursor-pointer disabled:opacity-50"
                >
                  <Download className="w-3.5 h-3.5" />
                  <span>Установить Ollama и модель автоматически</span>
                </button>
              </div>
            )}

            {/* Доступная автоустановка Ollama даже если что-то нашлось (как альтернатива) */}
            {scanData && scanData.models.length > 0 && (
              <div className="flex items-center justify-between text-[11px] text-neutral-400 px-1">
                <span>Хотите развернуть Ollama + {scanData.recommended_ollama_model} автоматически?</span>
                <button
                  type="button"
                  onClick={() => handleSetupLlm('install_ollama')}
                  disabled={isSettingUpLlm}
                  className="text-neutral-200 hover:text-white underline cursor-pointer font-mono"
                >
                  Установить Ollama ({scanData.recommended_ollama_model})
                </button>
              </div>
            )}

            {llmSetupLabel && (
              <div className="bg-neutral-950 border border-neutral-800 px-3 py-2 text-xs font-mono text-emerald-300 flex items-center gap-2">
                <RefreshCw className="w-3.5 h-3.5 animate-spin shrink-0" />
                <span className="truncate">{llmSetupLabel}</span>
              </div>
            )}

            {llmSetupError && (
              <div className="bg-neutral-950 border border-red-900/60 px-3 py-2 text-xs font-mono text-red-300 break-words">
                {llmSetupError}
              </div>
            )}
          </div>
        )}

        {/* STEP 3: CLEAN 2-BUTTON RESUME UPLOAD + LIVE LOGS + SEARCH QUERIES */}
        {activeStep === 3 && (
          <div className="space-y-3.5 max-h-[72vh] overflow-y-auto pr-1">
            {/* Две чистые кнопки загрузки: RU и EN (PDF / DOC / DOCX) */}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <label
                className={`p-4 bg-neutral-950 border transition-colors flex items-center justify-between gap-3 ${
                  isProcessingRu || isProcessingEn
                    ? 'opacity-60 cursor-wait border-neutral-800'
                    : ruDoneInfo || onboardingStatus?.step3_resumes?.has_ru
                      ? 'border-emerald-700/80 hover:border-emerald-500 cursor-pointer'
                      : 'border-neutral-700 hover:border-white cursor-pointer'
                }`}
              >
                <div className="min-w-0">
                  <div className="text-xs font-bold uppercase tracking-wider text-white">
                    Русское резюме
                  </div>
                  <div className="text-[11px] font-mono text-neutral-400 truncate mt-0.5">
                    {isProcessingRu
                      ? 'Обработка...'
                      : ruDoneInfo?.filename ||
                        (onboardingStatus?.step3_resumes?.has_ru ? 'Загружено (нажмите для замены)' : 'PDF или DOC / DOCX')}
                  </div>
                </div>
                <span className="h-8 px-3 bg-white text-neutral-950 text-[11px] font-bold uppercase tracking-wider flex items-center gap-1.5 shrink-0">
                  <Upload className="w-3.5 h-3.5" />
                  <span>Файл</span>
                </span>
                <input
                  type="file"
                  accept=".pdf,.doc,.docx"
                  disabled={isProcessingRu || isProcessingEn}
                  onChange={(e) => {
                    const f = e.target.files?.[0]
                    if (f) submitResumeUpload('ru', f)
                    e.target.value = ''
                  }}
                  className="hidden"
                />
              </label>

              <label
                className={`p-4 bg-neutral-950 border transition-colors flex items-center justify-between gap-3 ${
                  isProcessingRu || isProcessingEn
                    ? 'opacity-60 cursor-wait border-neutral-800'
                    : enDoneInfo || onboardingStatus?.step3_resumes?.has_en
                      ? 'border-sky-700/80 hover:border-sky-500 cursor-pointer'
                      : 'border-neutral-800 hover:border-neutral-500 cursor-pointer'
                }`}
              >
                <div className="min-w-0">
                  <div className="text-xs font-bold uppercase tracking-wider text-white">
                    Английское резюме
                  </div>
                  <div className="text-[11px] font-mono text-neutral-400 truncate mt-0.5">
                    {isProcessingEn
                      ? 'Обработка...'
                      : enDoneInfo?.filename ||
                        (onboardingStatus?.step3_resumes?.has_en
                          ? 'Загружено (нажмите для замены)'
                          : 'Опционально · PDF или DOC')}
                  </div>
                </div>
                <span className="h-8 px-3 bg-neutral-800 text-white text-[11px] font-bold uppercase tracking-wider flex items-center gap-1.5 shrink-0">
                  <Upload className="w-3.5 h-3.5" />
                  <span>Файл</span>
                </span>
                <input
                  type="file"
                  accept=".pdf,.doc,.docx"
                  disabled={isProcessingRu || isProcessingEn}
                  onChange={(e) => {
                    const f = e.target.files?.[0]
                    if (f) submitResumeUpload('en', f)
                    e.target.value = ''
                  }}
                  className="hidden"
                />
              </label>
            </div>

            {resumeStageLabel && (
              <div className="bg-neutral-950 border border-neutral-800 px-3 py-2 text-xs font-mono text-emerald-300 flex items-center gap-2">
                <RefreshCw className="w-3.5 h-3.5 animate-spin shrink-0" />
                <span>{resumeStageLabel}</span>
              </div>
            )}

            {resumeError && (
              <div className="bg-neutral-950 border border-red-900/60 px-3 py-2 text-xs font-mono text-red-300">
                {resumeError}
              </div>
            )}

            {/* Увеличенное окно логов обработки резюме */}
            <div className="bg-neutral-950 border border-neutral-800">
              <div className="px-3 py-1.5 border-b border-neutral-900 flex items-center justify-between text-[10px] font-mono uppercase tracking-wider text-neutral-400">
                <span>Логи обработки резюме и генерации Q&A</span>
                <span>{resumeLogs.length} строк</span>
              </div>
              <div className="h-52 overflow-y-auto p-3 font-mono text-[11px] leading-relaxed text-neutral-300 space-y-1 scroll-dark">
                {resumeLogs.length === 0 ? (
                  <div className="text-neutral-600">
                    Выберите файл резюме выше — здесь в реальном времени отобразятся извлечение текста, запросы к нейросети, генерация Q&A и поисковых ключей.
                  </div>
                ) : (
                  resumeLogs.map((line, idx) => (
                    <div
                      key={idx}
                      className={
                        line.includes('ОШИБКА')
                          ? 'text-red-400'
                          : line.includes('Готово!') || line.includes('сохранён') || line.includes('обновлена')
                            ? 'text-emerald-300'
                            : 'text-neutral-300'
                      }
                    >
                      {line}
                    </div>
                  ))
                )}
                <div ref={resumeLogsEndRef} />
              </div>
            </div>

            {/* 3.3 Generated Search Queries & Finish */}
            {step3HasResume && (
              <div className="bg-neutral-950 border border-neutral-800 p-4 space-y-3">
                <div className="text-xs font-bold uppercase tracking-wider text-white">
                  Ключевые поисковые запросы для старта
                </div>
                <div>
                  <label className="block text-[11px] font-mono text-neutral-400 mb-1">
                    Поисковые запросы (через запятую):
                  </label>
                  <input
                    type="text"
                    value={queriesInput}
                    onChange={(e) => setQueriesInput(e.target.value)}
                    placeholder="Java, Kotlin, Spring Boot, AI Backend"
                    className="w-full h-9 px-3 bg-neutral-900 border border-neutral-800 focus:border-neutral-500 outline-none text-xs font-mono text-white"
                  />
                </div>
                <div className="flex flex-wrap items-center gap-4">
                  <div className="flex-1 min-w-[160px]">
                    <label className="block text-[11px] font-mono text-neutral-400 mb-1">Город</label>
                    <input
                      type="text"
                      value={cityInput}
                      onChange={(e) => setCityInput(e.target.value)}
                      placeholder="Москва"
                      className="w-full h-8 px-3 bg-neutral-900 border border-neutral-800 focus:border-neutral-500 outline-none text-xs font-mono text-white"
                    />
                  </div>
                  <label className="flex items-center gap-2 text-xs text-neutral-300 pt-4 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={onlyRemote}
                      onChange={(e) => setOnlyRemote(e.target.checked)}
                      className="accent-white"
                    />
                    <span>Только удалённая работа</span>
                  </label>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-neutral-800">
                  <span className="text-[11px] font-mono text-amber-300">
                    {(onboardingStatus?.step3_resumes?.needs_review_count ?? 0) > 0
                      ? `Заполните ${onboardingStatus?.step3_resumes?.needs_review_count} отмеченных ответа (зарплата/виза/сроки) во вкладке Q&A`
                      : 'Проверьте сгенерированные ответы перед первым запуском'}
                  </span>
                  <div className="flex items-center gap-2">
                    {onClose && (
                      <button
                        type="button"
                        disabled={isSavingSearch}
                        onClick={() => handleFinishToQa(false)}
                        className="h-9 px-3.5 bg-neutral-800 hover:bg-neutral-700 text-neutral-100 text-xs font-semibold cursor-pointer"
                      >
                        В студию
                      </button>
                    )}
                    <button
                      type="button"
                      disabled={isSavingSearch}
                      onClick={() => handleFinishToQa(true)}
                      className="h-9 px-4 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider flex items-center gap-2 cursor-pointer"
                    >
                      <span>Вопросы и ответы</span>
                      <ArrowRight className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
