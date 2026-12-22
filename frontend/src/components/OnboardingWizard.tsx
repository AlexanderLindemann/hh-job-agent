import React, { useState, useEffect, useCallback, useRef } from 'react'
import {
  Stepper,
  StepperDescription,
  StepperIndicator,
  StepperItem,
  StepperSeparator,
  StepperTitle,
  StepperTrigger
} from '@/components/ui/stepper'
import {
  type BridgeHealthResult,
  type BridgeProbeState,
  apiFetch,
  probeBridgeHealth,
  readNdjsonStream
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
  auto_started_provider: string | null
  auto_loaded_previous_model: string | null
}

interface OnboardingWizardProps {
  bridgeState: BridgeProbeState
  bridgeError?: string | null
  onboardingStatus: OnboardingStatusPayload | null
  isManualOpen?: boolean
  initialStep?: 1 | 2 | 3
  onRetryBridge: () => Promise<BridgeHealthResult>
  onRefreshOnboarding: () => Promise<OnboardingStatusPayload | null>
  onComplete: () => void
  onClose?: () => void
}

// Прогресс Шага 2 привязан к реальным стадиям поиска нейросетей (stage-события стрима):
// 4 стадии сканирования + финальный результат = 5 шагов заполнения прогресс-бара.
const SCAN_STAGE_TOTAL = 4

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
  onComplete,
  onClose
}) => {
  const [activeStep, setActiveStep] = useState<1 | 2 | 3>(() => {
    if (isManualOpen && initialStep && bridgeState === 'online') return initialStep
    return 1
  })

  const [isConnectingBridge, setIsConnectingBridge] = useState(false)
  const [bridgeFeedback, setBridgeFeedback] = useState<string | null>(null)
  const [copiedCmd, setCopiedCmd] = useState(false)

  const [connectStage, setConnectStage] = useState<'wake' | 'probe' | 'online'>('probe')
  const [agentUpdateState, setAgentUpdateState] = useState<'idle' | 'checking' | 'updating' | 'restarting' | 'outdated' | 'done'>('idle')
  const [agentUpdateLabel, setAgentUpdateLabel] = useState<string>('Проверка версии агента')
  const [agentUpdateProgress, setAgentUpdateProgress] = useState<number>(0)
  const agentUpdateStartedRef = useRef(false)
  const autoPairAttemptedRef = useRef(false)
  const autoAdvanceDoneRef = useRef(false)
  const llmScanAttemptedRef = useRef(false)
  const connectStartedAtRef = useRef<number | null>(null)
  const [connectElapsedSec, setConnectElapsedSec] = useState(0)
  const [showInstallFallback, setShowInstallFallback] = useState(false)

  const [scanData, setScanData] = useState<ScanLlmResponse | null>(null)
  const [isScanningLlm, setIsScanningLlm] = useState(false)
  const [selectedModelKey, setSelectedModelKey] = useState<string>('')
  const [isSettingUpLlm, setIsSettingUpLlm] = useState(false)
  const [llmLogs, setLlmLogs] = useState<string[]>([])
  const [llmSetupError, setLlmSetupError] = useState<string | null>(null)
  const llmLogsEndRef = useRef<HTMLDivElement>(null)
  const [scanStageCount, setScanStageCount] = useState(0)
  const [scanProgressPct, setScanProgressPct] = useState(0)
  const [scanStageLabel, setScanStageLabel] = useState<string | null>(null)

  const [isProcessingRu, setIsProcessingRu] = useState(false)
  const [isProcessingEn, setIsProcessingEn] = useState(false)
  const [resumeError, setResumeError] = useState<string | null>(null)
  const [resumeLogs, setResumeLogs] = useState<string[]>([])
  const [ruUploaded, setRuUploaded] = useState(false)
  const [enUploaded, setEnUploaded] = useState(false)
  const ruInputRef = useRef<HTMLInputElement>(null)
  const enInputRef = useRef<HTMLInputElement>(null)
  const [step3Verify, setStep3Verify] = useState<'idle' | 'checking' | 'ok'>('idle')
  const step3VerifyStartedRef = useRef(false)
  const resumeLogsEndRef = useRef<HTMLDivElement>(null)

  const osName = detectBrowserOs()
  const installOrigin =
    typeof window !== 'undefined' && window.location.origin.startsWith('http')
      ? window.location.origin
      : 'https://hh-job-agent.vercel.app'
  const installCommand =
    osName === 'Windows'
      ? `irm ${installOrigin}/install/install.ps1 | iex`
      : `curl -fsSL ${installOrigin}/install/install.sh | bash`

  useEffect(() => {
    llmLogsEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [llmLogs, llmSetupError])

  useEffect(() => {
    resumeLogsEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [resumeLogs, resumeError])

  // При необходимости авторизации внешнего веб-клиента автоматически запускаем сопряжение без ручного ввода кодов/адресов.
  useEffect(() => {
    if (bridgeState === 'auth_required' && !autoPairAttemptedRef.current) {
      autoPairAttemptedRef.current = true
      setConnectStage('wake')
      window.location.href = 'hhagent://pair'
    }
    if (bridgeState === 'online') {
      autoPairAttemptedRef.current = false
    }
  }, [bridgeState])

  // Шаг 1: реальная проверка подключённого агента и автоматическое обновление при наличии изменений.
  const runAgentUpdateCheck = useCallback(async () => {
    if (agentUpdateStartedRef.current) return
    agentUpdateStartedRef.current = true
    setAgentUpdateState('checking')
    setAgentUpdateLabel('Проверка версии агента...')
    setAgentUpdateProgress(42)

    let needsRestartWait = false
    let finalLabel = 'Агент актуален'
    let isOutdatedAgent = false

    try {
      const res = await apiFetch('/api/agent/check_update_stream', { method: 'POST' })
      if (res.status === 404) {
        isOutdatedAgent = true
      } else if (res.ok && res.body) {
        await readNdjsonStream<{
          type: string
          stage?: string
          progress?: number
          label?: string
          updated?: boolean
          restarting?: boolean
        }>(res, (evt) => {
          if (typeof evt.progress === 'number') {
            setAgentUpdateProgress(Math.max(42, Math.min(evt.progress, 98)))
          }
          if (evt.label) {
            setAgentUpdateLabel(evt.label)
          }
          if (evt.type === 'stage') {
            if (evt.stage === 'pull' || evt.stage === 'deps' || evt.stage === 'build') {
              setAgentUpdateState('updating')
            } else if (evt.stage === 'restart') {
              setAgentUpdateState('restarting')
            }
          } else if (evt.type === 'result') {
            if (evt.restarting) {
              needsRestartWait = true
              setAgentUpdateState('restarting')
            } else if (evt.label) {
              finalLabel = evt.label
            }
          }
        })
      }
    } catch {
      // Обрыв при перезапуске или временная сетевая ошибка — обрабатывается ниже.
    }

    if (isOutdatedAgent) {
      await onRefreshOnboarding()
      setAgentUpdateLabel('Требуется однократное обновление агента')
      setAgentUpdateProgress(100)
      setAgentUpdateState('outdated')
      return
    }

    if (needsRestartWait) {
      setAgentUpdateState('restarting')
      setAgentUpdateLabel('Перезапуск обновлённого агента...')
      setAgentUpdateProgress(92)
      await new Promise((r) => window.setTimeout(r, 2000))
      let backOnline = false
      for (let attempt = 0; attempt < 18; attempt++) {
        const probe = await probeBridgeHealth()
        if (probe.state === 'online') {
          backOnline = true
          break
        }
        await new Promise((r) => window.setTimeout(r, 1500))
      }
      if (backOnline) {
        await onRetryBridge()
      }
      finalLabel = 'Агент обновлён'
    }

    await onRefreshOnboarding()
    setAgentUpdateLabel(finalLabel)
    setAgentUpdateProgress(100)
    setAgentUpdateState('done')
  }, [onRefreshOnboarding, onRetryBridge])

  useEffect(() => {
    if (bridgeState !== 'online') {
      setActiveStep(1)
      agentUpdateStartedRef.current = false
      autoAdvanceDoneRef.current = false
      llmScanAttemptedRef.current = false
      setAgentUpdateState('idle')
      setAgentUpdateProgress(0)
      return
    }
    setConnectStage('online')
    if (activeStep === 1 && !agentUpdateStartedRef.current) {
      void runAgentUpdateCheck()
    }
  }, [bridgeState, activeStep, runAgentUpdateCheck])

  useEffect(() => {
    if (
      bridgeState !== 'online' ||
      activeStep !== 1 ||
      agentUpdateState !== 'done' ||
      isManualOpen ||
      autoAdvanceDoneRef.current
    ) {
      return
    }
    if (!onboardingStatus) return
    autoAdvanceDoneRef.current = true
    const timer = window.setTimeout(() => {
      if (!onboardingStatus.step2_llm_ready) {
        setActiveStep(2)
      } else if (!onboardingStatus.step3_resumes?.has_ru && !onboardingStatus.step3_resumes?.has_en) {
        setActiveStep(3)
      } else {
        onComplete()
      }
    }, 650)
    return () => window.clearTimeout(timer)
  }, [bridgeState, activeStep, agentUpdateState, isManualOpen, onboardingStatus, onComplete])

  useEffect(() => {
    if (bridgeState === 'online') {
      connectStartedAtRef.current = null
      setConnectElapsedSec(0)
      return
    }
    if (connectStartedAtRef.current === null) {
      connectStartedAtRef.current = Date.now()
      setConnectElapsedSec(0)
    }
    const timer = window.setInterval(() => {
      if (connectStartedAtRef.current !== null) {
        setConnectElapsedSec(Math.floor((Date.now() - connectStartedAtRef.current) / 1000))
      }
    }, 1000)
    return () => window.clearInterval(timer)
  }, [bridgeState])

  const runLlmScan = useCallback(async () => {
    if (bridgeState !== 'online') return
    llmScanAttemptedRef.current = true
    setIsScanningLlm(true)
    setLlmSetupError(null)
    setScanStageCount(0)
    setScanProgressPct(5)
    setScanStageLabel('Запуск поиска локальных нейросетей...')
    try {
      const res = await apiFetch('/api/onboarding/scan_llm_stream')
      let data: ScanLlmResponse | undefined
      if (res.status === 404) {
        // Фолбэк для старой версии локального агента без потокового эндпоинта scan_llm_stream.
        const fallbackRes = await apiFetch('/api/onboarding/scan_llm')
        if (!fallbackRes.ok) {
          throw new Error(`HTTP ${fallbackRes.status}`)
        }
        data = (await fallbackRes.json()) as ScanLlmResponse
        setScanProgressPct(100)
        setScanStageLabel('Поиск нейросетей завершён')
      } else {
        let seenStages = 0
        await readNdjsonStream<{
          type: string
          progress?: number
          label?: string
          message?: string
          data?: ScanLlmResponse
        }>(
          res,
          (evt) => {
            if (evt.type === 'stage') {
              seenStages += 1
              setScanStageCount(seenStages)
              if (typeof evt.progress === 'number') {
                setScanProgressPct(Math.max(5, Math.min(evt.progress, 99)))
              } else {
                setScanProgressPct(Math.min((seenStages / (SCAN_STAGE_TOTAL + 1)) * 100, 95))
              }
              if (evt.label) setScanStageLabel(evt.label)
            } else if (evt.type === 'error') {
              throw new Error(evt.message || 'Поиск нейросетей завершился с ошибкой')
            } else if (evt.type === 'result' && evt.data) {
              setScanProgressPct(100)
              if (evt.label) setScanStageLabel(evt.label)
              data = evt.data
            }
          }
        )
      }
      if (!data) throw new Error('Поиск завершился без результата')
      const result = data
      setScanData(result)

      const configuredUrl = onboardingStatus?.step2_config?.lm_studio_url?.replace(/\/+$/, '') || ''
      const configuredModel = onboardingStatus?.step2_config?.model_name || ''
      const matchedConfigured = configuredModel
        ? result.models.find(
            (m) =>
              m.model_id === configuredModel &&
              (!configuredUrl || m.base_url.replace(/\/+$/, '') === configuredUrl)
          )
        : undefined

      if (matchedConfigured) {
        setSelectedModelKey(`${matchedConfigured.base_url}||${matchedConfigured.model_id}`)
      } else if (result.recommended_model) {
        setSelectedModelKey(`${result.recommended_model.base_url}||${result.recommended_model.model_id}`)
      }
    } catch (err) {
      setLlmSetupError(
        `Не удалось найти модели: ${err instanceof Error ? err.message : String(err)}`
      )
    } finally {
      setIsScanningLlm(false)
    }
  }, [bridgeState, onboardingStatus?.step2_config?.lm_studio_url, onboardingStatus?.step2_config?.model_name])

  useEffect(() => {
    if (bridgeState === 'online' && activeStep === 2 && !scanData && !isScanningLlm && !llmScanAttemptedRef.current) {
      runLlmScan()
    }
  }, [bridgeState, activeStep, scanData, isScanningLlm, runLlmScan])

  // Прогресс заполнения привязан напрямую к реальному стриму стадий поиска нейросетей (evt.progress 0..100).
  const scanFillPct = isScanningLlm
    ? Math.max(scanProgressPct, Math.min((scanStageCount / (SCAN_STAGE_TOTAL + 1)) * 100, 95))
    : scanData
      ? 100
      : 0

  const handleLaunchAgent = () => {
    setConnectStage('wake')
    setBridgeFeedback(null)
    if (bridgeState === 'auth_required') {
      window.location.href = 'hhagent://pair'
      return
    }
    if (bridgeState === 'degraded') {
      window.location.href = 'hhagent://restart'
      void apiFetch('/api/restart_agent', { method: 'POST' }).catch(() => {})
      return
    }
    window.location.href = 'hhagent://start'
  }

  const handleBridgeConnect = async (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    if (isConnectingBridge) return
    setIsConnectingBridge(true)
    setBridgeFeedback(null)

    // Синхронно запускаем обработчик протокола прямо внутри клика, пока активен user gesture Chrome.
    if (bridgeState === 'auth_required') {
      setConnectStage('wake')
      window.location.href = 'hhagent://pair'
    } else if (bridgeState === 'degraded') {
      setConnectStage('wake')
      try {
        const restartRes = await apiFetch('/api/restart_agent', { method: 'POST' })
        if (!restartRes.ok) {
          window.location.href = 'hhagent://restart'
        }
      } catch {
        window.location.href = 'hhagent://restart'
      }
    } else if (bridgeState === 'offline') {
      setConnectStage('wake')
      window.location.href = 'hhagent://start'
    }

    try {
      for (let attempt = 0; attempt < 8; attempt++) {
        await new Promise((r) => window.setTimeout(r, attempt === 0 ? 900 : 1200))
        const res = await onRetryBridge()
        if (res.state === 'online') {
          setBridgeFeedback(null)
          await onRefreshOnboarding()
          return
        }
        if (res.state === 'auth_required') {
          setBridgeFeedback('Подтвердите подключение в окне браузера.')
          return
        }
      }
      if (bridgeState === 'degraded') {
        setBridgeFeedback('Перезапуск агента затянулся — нажмите ещё раз или подтвердите открытие в браузере.')
      } else {
        setBridgeFeedback('Подтвердите открытие HH Job Agent Bridge в окне браузера, если появилось уведомление.')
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
    }
  }

  const appendLlmLog = (line: string) => {
    setLlmLogs((prev) => (prev[prev.length - 1] === line ? prev : [...prev, line]))
  }

  const handleSetupLlm = async (mode: 'connect' | 'install_ollama') => {
    if (isSettingUpLlm) return
    setIsSettingUpLlm(true)
    setLlmSetupError(null)
    setLlmLogs([
      mode === 'install_ollama' ? 'Подготовка установки Ollama...' : 'Подключение к нейросети...'
    ])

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
          appendLlmLog(evt.label)
        } else if (evt.type === 'error') {
          setLlmSetupError(evt.message || 'Ошибка подключения нейросети')
        } else if (evt.type === 'result') {
          finishedOk = true
        }
      })
      if (finishedOk) {
        appendLlmLog('Нейросеть готова к работе.')
        await onRefreshOnboarding()
        setActiveStep(3)
      }
    } catch (err) {
      setLlmSetupError(err instanceof Error ? err.message : String(err))
    } finally {
      setIsSettingUpLlm(false)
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
    appendResumeLog(`Загрузка файла: ${file.name}`)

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
      }>(res, (evt) => {
        if (evt.type === 'stage' && evt.label) {
          appendResumeLog(evt.label)
        } else if (evt.type === 'log' && evt.text) {
          appendResumeLog(evt.text)
        } else if (evt.type === 'error') {
          const errText = evt.message || 'Ошибка обработки резюме'
          setResumeError(errText)
          appendResumeLog(`Ошибка: ${errText}`)
        } else if (evt.type === 'result') {
          if (lang === 'ru') setRuUploaded(true)
          else setEnUploaded(true)
        }
      })

      await onRefreshOnboarding()
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setResumeError(msg)
      appendResumeLog(`Ошибка: ${msg}`)
    } finally {
      setBusy(false)
    }
  }

  const step1Done = bridgeState === 'online' && (agentUpdateState === 'done' || agentUpdateState === 'outdated')
  const isAgentOutdated = bridgeState === 'online' && agentUpdateState === 'outdated'
  const step1Working =
    bridgeState === 'online' &&
    (agentUpdateState === 'idle' ||
      agentUpdateState === 'checking' ||
      agentUpdateState === 'updating' ||
      agentUpdateState === 'restarting')
  const connectProgressPct =
    bridgeState !== 'online'
      ? bridgeState === 'checking'
        ? 28
        : 14
      : step1Done
        ? 100
        : Math.max(36, agentUpdateProgress)
  const connectSteps = [
    {
      label:
        bridgeState === 'degraded'
          ? 'Перезапуск локального агента'
          : bridgeState === 'offline'
            ? 'Запуск локального агента'
            : 'Подключение к локальному агенту',
      done: bridgeState === 'online',
      active: bridgeState !== 'online'
    },
    {
      label:
        bridgeState === 'online' && agentUpdateState !== 'idle'
          ? agentUpdateLabel
          : 'Проверка и автообновление агента',
      done: step1Done,
      active: step1Working
    },
    {
      label: 'Агент готов к работе',
      done: step1Done,
      active: false
    }
  ] as const

  const step2Done = Boolean(onboardingStatus?.step2_llm_ready)
  const hasRu = ruUploaded || Boolean(onboardingStatus?.step3_resumes?.has_ru)
  const hasEn = enUploaded || Boolean(onboardingStatus?.step3_resumes?.has_en)
  const step3HasResume = hasRu || hasEn
  const canClose = step1Done && (isManualOpen || (step2Done && step3HasResume))

  useEffect(() => {
    if (
      isManualOpen ||
      bridgeState !== 'online' ||
      activeStep !== 3 ||
      !step3HasResume ||
      ruUploaded ||
      enUploaded ||
      isProcessingRu ||
      isProcessingEn ||
      step3VerifyStartedRef.current
    ) {
      return
    }
    step3VerifyStartedRef.current = true
    setStep3Verify('checking')
    window.setTimeout(() => setStep3Verify('ok'), 1500)
    window.setTimeout(() => onComplete(), 2900)
  }, [isManualOpen, bridgeState, activeStep, step3HasResume, ruUploaded, enUploaded, isProcessingRu, isProcessingEn, onComplete])

  const configuredModelKey =
    onboardingStatus?.step2_config?.lm_studio_url && onboardingStatus?.step2_config?.model_name
      ? `${onboardingStatus.step2_config.lm_studio_url.replace(/\/+$/, '')}||${onboardingStatus.step2_config.model_name}`
      : ''
  const normalizedSelectedKey = selectedModelKey
    ? `${selectedModelKey.split('||')[0].replace(/\/+$/, '')}||${selectedModelKey.split('||')[1] || ''}`
    : ''
  const isSelectedAlreadyConfigured =
    step2Done && Boolean(configuredModelKey) && normalizedSelectedKey === configuredModelKey
  const selectedModelLoaded = Boolean(
    scanData?.models.find((m) => `${m.base_url}||${m.model_id}` === selectedModelKey)?.loaded
  )

  const isBusyAny = isConnectingBridge || isSettingUpLlm || step1Working || isProcessingRu || isProcessingEn

  const handleStepSelect = (step: number) => {
    if (isBusyAny) return
    if (step === 1) setActiveStep(1)
    else if (step === 2 && step1Done) setActiveStep(2)
    else if (step === 3 && step1Done && step2Done) setActiveStep(3)
  }

  const handlePrimaryContinue = () => {
    if (activeStep === 1) {
      if (step1Working) return
      if (step1Done) {
        setActiveStep(2)
      } else {
        handleBridgeConnect()
      }
      return
    }
    if (activeStep === 2) {
      if (scanData && scanData.models.length === 0) {
        handleSetupLlm('install_ollama')
      } else {
        // Для любой выбранной модели бэкенд выполняет реальную цепочку:
        // проверка сервера → выгрузка других моделей / загрузка выбранной
        // (уже загруженная не перегружается) → тестовый опрос нейросети.
        handleSetupLlm('connect')
      }
      return
    }
    if (activeStep === 3 && step3HasResume) {
      onComplete()
    }
  }

  const showStep3Logs =
    resumeLogs.length > 0 || isProcessingRu || isProcessingEn || Boolean(resumeError)
  const showStep2Logs = isSettingUpLlm || llmLogs.length > 0 || Boolean(llmSetupError)

  const primaryLabel =
    activeStep === 1
      ? isConnectingBridge || step1Working
        ? bridgeState === 'degraded'
          ? 'Перезапуск...'
          : 'Запуск...'
        : step1Done
          ? 'Продолжить'
          : bridgeState === 'degraded'
            ? 'Перезапустить агента'
            : bridgeState === 'offline'
              ? 'Запустить агента'
              : 'Подключить'
      : activeStep === 2
        ? isSettingUpLlm
          ? 'Подключение...'
          : scanData && scanData.models.length === 0 && !isSelectedAlreadyConfigured
            ? 'Установить и продолжить'
            : selectedModelLoaded
              ? 'Проверить нейросеть'
              : 'Продолжить'
        : 'Завершить'

  const primaryDisabled =
    activeStep === 1
      ? isConnectingBridge || bridgeState === 'checking' || step1Working
      : activeStep === 2
        ? isSettingUpLlm ||
          isScanningLlm ||
          (!isSelectedAlreadyConfigured &&
            Boolean(scanData && scanData.models.length > 0 && !selectedModelKey))
        : !step3HasResume || isProcessingRu || isProcessingEn

  return (
    <main className="fixed inset-0 z-50 bg-[#09090b] text-neutral-100 flex flex-col items-center justify-center px-6 py-8 overflow-y-auto font-sans">
      <div className="w-full max-w-[600px] flex flex-col">
        <div className="h-8 mb-6 flex items-center justify-end shrink-0">
          {canClose && onClose && (
            <button
              type="button"
              onClick={onClose}
              className="text-xs text-neutral-500 hover:text-white transition-colors px-2 py-1 rounded-md cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
            >
              Закрыть
            </button>
          )}
        </div>

        <Stepper
          value={activeStep}
          onValueChange={handleStepSelect}
          className="mb-10 shrink-0"
        >
          <StepperItem step={1} completed={step1Done}>
            <StepperTrigger disabled={isBusyAny}>
              <StepperIndicator />
              <div>
                <StepperTitle>Агент</StepperTitle>
                <StepperDescription className="max-sm:hidden">Подключение</StepperDescription>
              </div>
            </StepperTrigger>
            <StepperSeparator />
          </StepperItem>

          <StepperItem step={2} completed={step2Done}>
            <StepperTrigger disabled={!step1Done || isBusyAny}>
              <StepperIndicator />
              <div>
                <StepperTitle>Нейросеть</StepperTitle>
                <StepperDescription className="max-sm:hidden">Выбор модели</StepperDescription>
              </div>
            </StepperTrigger>
            <StepperSeparator />
          </StepperItem>

          <StepperItem step={3} completed={step3HasResume}>
            <StepperTrigger disabled={!step1Done || !step2Done || isBusyAny}>
              <StepperIndicator />
              <div>
                <StepperTitle>Резюме</StepperTitle>
                <StepperDescription className="max-sm:hidden">Загрузка файла</StepperDescription>
              </div>
            </StepperTrigger>
            <StepperSeparator />
          </StepperItem>
        </Stepper>

        <div key={activeStep} className="h-[380px] shrink-0 flex flex-col animate-step-in">
          {activeStep === 1 && (
            <div className="h-full flex flex-col">
              <div className="mb-4 shrink-0">
                <h1 className="text-xl font-medium tracking-tight text-white">
                  {isAgentOutdated
                    ? 'Нужно обновить агента'
                    : step1Done
                      ? 'Агент готов'
                      : step1Working
                        ? agentUpdateState === 'updating' || agentUpdateState === 'restarting'
                          ? 'Обновление агента'
                          : 'Проверка агента'
                        : 'Подключение к агенту'}
                </h1>
              </div>

              <div className="shrink-0 space-y-3">
                <div className="flex items-center justify-between text-xs" role="status" aria-live="polite">
                  <span className={step1Done ? 'text-neutral-300' : 'text-neutral-400'}>
                    {step1Done
                      ? agentUpdateLabel
                      : step1Working
                        ? agentUpdateLabel
                        : bridgeState === 'degraded'
                          ? 'Восстанавливаем работу локального агента'
                          : bridgeState === 'offline' && !isConnectingBridge && connectElapsedSec >= 2
                            ? 'Агент выгружен — нажмите «Запустить агента»'
                            : connectStage === 'wake'
                              ? 'Запускаем установленного агента'
                              : 'Устанавливаем соединение'}
                  </span>
                  <span className="text-neutral-500 font-mono tabular-nums">
                    {bridgeState === 'online'
                      ? `${Math.round(connectProgressPct)}%`
                      : connectElapsedSec > 0
                        ? `${connectElapsedSec}s`
                        : '\u00A0'}
                  </span>
                </div>
                <progress
                  className="wizard-progress w-full h-1.5"
                  max={100}
                  value={Math.round(connectProgressPct)}
                  data-complete={step1Done ? 'true' : 'false'}
                  aria-label="Подключение и проверка агента"
                />

                <ul className="space-y-1.5 pt-1">
                  {connectSteps.map((s, idx) => (
                    <li key={idx} className="flex items-center gap-2.5 text-xs">
                      {s.done ? (
                        <span className="shrink-0 w-3.5 h-3.5 rounded-full bg-white/90 flex items-center justify-center animate-check-in">
                          <svg
                            viewBox="0 0 12 12"
                            className="w-2 h-2 text-neutral-950"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                          >
                            <path d="M2 6.5L5 9L10 3" strokeLinecap="round" strokeLinejoin="round" />
                          </svg>
                        </span>
                      ) : s.active ? (
                        <span className="shrink-0 w-3.5 h-3.5 rounded-full border border-white/50 flex items-center justify-center">
                          <span className="w-1.5 h-1.5 rounded-full bg-white animate-pulse" />
                        </span>
                      ) : (
                        <span className="shrink-0 w-3.5 h-3.5 rounded-full border border-white/15" />
                      )}
                      <span className={s.done ? 'text-neutral-200' : s.active ? 'text-neutral-300' : 'text-neutral-500'}>
                        {s.label}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>

              <div className="mt-5 flex-1 min-h-0 overflow-y-auto scroll-dark space-y-3">
                {bridgeFeedback && (
                  <p className="text-xs text-neutral-300" role="status">
                    {bridgeFeedback}
                  </p>
                )}

                {isAgentOutdated && (
                  <div className="bg-white/[0.04] rounded-xl p-4 space-y-3 border border-white/15">
                    <p className="text-xs text-neutral-200 leading-relaxed">
                      На компьютере запущена старая версия агента (до добавления автообновления). Выполните один раз команду обновления — после этого все обновления будут устанавливаться автоматически:
                    </p>
                    <div className="bg-black/40 rounded-lg px-3 py-2 flex items-center justify-between gap-3">
                      <code className="text-xs font-mono text-neutral-100 truncate select-all">
                        {installCommand}
                      </code>
                      <button
                        type="button"
                        onClick={handleCopyCommand}
                        className="text-xs font-medium text-neutral-950 bg-white hover:bg-neutral-200 px-2.5 py-1 rounded-md transition-colors shrink-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
                      >
                        {copiedCmd ? 'Скопировано' : 'Копировать'}
                      </button>
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <button
                        type="button"
                        onClick={() => {
                          agentUpdateStartedRef.current = false
                          setAgentUpdateState('idle')
                          void runAgentUpdateCheck()
                        }}
                        className="text-xs text-neutral-300 hover:text-white underline underline-offset-2 cursor-pointer"
                      >
                        Проверить снова после обновления
                      </button>
                    </div>
                  </div>
                )}

                {bridgeState === 'degraded' && (
                  <div className="bg-white/[0.03] rounded-xl p-4 flex items-center justify-between gap-3">
                    <span className="text-xs text-neutral-300" title={bridgeError || undefined}>
                      Локальный агент перестал отвечать — перезапускаем его автоматически.
                    </span>
                    <button
                      type="button"
                      onClick={() => void handleBridgeConnect()}
                      disabled={isConnectingBridge}
                      className="text-xs font-medium text-neutral-950 bg-white hover:bg-neutral-200 px-3 py-1.5 rounded-lg transition-colors shrink-0 cursor-pointer disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
                    >
                      Перезапустить
                    </button>
                  </div>
                )}

                {bridgeState === 'auth_required' && (
                  <div className="bg-white/[0.03] rounded-xl p-4 flex items-center justify-between gap-3">
                    <span className="text-xs text-neutral-300">
                      Подтвердите автоматическое подключение локального агента в браузере.
                    </span>
                    <button
                      type="button"
                      onClick={handleLaunchAgent}
                      className="text-xs font-medium text-neutral-950 bg-white hover:bg-neutral-200 px-3 py-1.5 rounded-lg transition-colors shrink-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
                    >
                      Подключить агента
                    </button>
                  </div>
                )}

                {bridgeState === 'offline' && connectElapsedSec >= 2 && (
                  <div className="bg-white/[0.03] rounded-xl p-4 space-y-2.5">
                    <p className="text-xs text-neutral-300 leading-relaxed">
                      Агент выгружается после простоя. Нажмите «Запустить агента» и подтвердите открытие в окне браузера (можно поставить галочку «Всегда разрешать»).
                    </p>
                  </div>
                )}

                {!step1Done && bridgeState !== 'online' && connectElapsedSec >= 2 && (
                  <div className="space-y-3 pt-1 border-t border-white/[0.06]">
                    <div className="flex flex-wrap items-center gap-4 text-xs text-neutral-500">
                      <button
                        type="button"
                        onClick={() => setShowInstallFallback((v) => !v)}
                        className="hover:text-neutral-200 transition-colors cursor-pointer"
                      >
                        {showInstallFallback ? 'Скрыть установку' : 'Агент не установлен?'}
                      </button>
                    </div>

                    {showInstallFallback && (
                      <div className="bg-white/[0.04] rounded-xl px-4 py-3 flex items-center justify-between gap-3">
                        <code className="text-xs font-mono text-neutral-200 truncate select-all">
                          {installCommand}
                        </code>
                        <button
                          type="button"
                          onClick={handleCopyCommand}
                          className="text-xs font-medium text-neutral-300 hover:text-white px-2.5 py-1.5 rounded-lg bg-white/[0.06] hover:bg-white/[0.12] transition-colors shrink-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
                        >
                          {copiedCmd ? 'Скопировано' : 'Копировать'}
                        </button>
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          )}

          {activeStep === 2 && (
            <div className="h-full flex flex-col">
              <div className="flex items-baseline justify-between gap-3 mb-4 shrink-0">
                <h1 className="text-xl font-medium tracking-tight text-white">
                  Локальная нейросеть
                </h1>
                <button
                  type="button"
                  onClick={runLlmScan}
                  disabled={isScanningLlm || isSettingUpLlm}
                  className="text-xs text-neutral-400 hover:text-white transition-colors cursor-pointer disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40 rounded px-1.5 py-0.5"
                >
                  {isScanningLlm ? 'Поиск...' : 'Обновить'}
                </button>
              </div>

              <div className="h-[224px] shrink-0">
                {isScanningLlm && !scanData ? (
                  <div className="h-full bg-white/[0.03] rounded-xl p-5 flex flex-col justify-center gap-3.5">
                    <div className="flex items-center justify-between text-xs" role="status" aria-live="polite">
                      <span className="text-neutral-300">
                        Поиск локальных нейросетей
                      </span>
                      <span className="text-neutral-500 font-mono tabular-nums">
                        {Math.round(scanFillPct)}%
                      </span>
                    </div>

                    <progress
                      className="wizard-progress w-full h-1.5"
                      max={100}
                      value={Math.round(scanFillPct)}
                      data-complete={scanFillPct >= 100 ? 'true' : 'false'}
                      aria-label="Поиск локальных нейросетей"
                    />

                    <p className="text-xs text-neutral-500 truncate">
                      {scanStageLabel || 'Подключение выполнится сразу после завершения поиска'}
                    </p>
                  </div>
                ) : scanData && scanData.models.length > 0 ? (
                  <div className="h-full flex flex-col">
                    {isScanningLlm && (
                      <div className="mb-2.5 shrink-0 space-y-1.5" role="status" aria-live="polite">
                        <div className="flex items-center justify-between text-[11px] text-neutral-400">
                          <span className="truncate">{scanStageLabel || 'Поиск локальных нейросетей...'}</span>
                          <span className="font-mono tabular-nums shrink-0 ml-2">{Math.round(scanFillPct)}%</span>
                        </div>
                        <progress
                          className="wizard-progress w-full h-1"
                          max={100}
                          value={Math.round(scanFillPct)}
                          aria-label="Обновление списка локальных нейросетей"
                        />
                      </div>
                    )}
                    <div
                      role="radiogroup"
                      aria-label="Доступные модели"
                      className="flex-1 min-h-0 overflow-y-auto space-y-2 pr-1 scroll-dark"
                    >
                    {scanData.models.map((m) => {
                      const key = `${m.base_url}||${m.model_id}`
                      const isSelected = selectedModelKey === key
                      return (
                        <label
                          key={key}
                          className={`flex items-center justify-between gap-3 px-4 py-3 rounded-xl cursor-pointer transition-colors ${
                            isSelected
                              ? 'bg-white/[0.11] text-white'
                              : 'bg-white/[0.03] hover:bg-white/[0.06] text-neutral-300'
                          }`}
                        >
                          <div className="flex items-center gap-3 min-w-0">
                            <input
                              type="radio"
                              name="llm_model_pick"
                              checked={isSelected}
                              disabled={isSettingUpLlm}
                              onChange={() => setSelectedModelKey(key)}
                              className="accent-white shrink-0"
                            />
                            <div className="min-w-0">
                              <div className="text-sm font-medium truncate">
                                {m.short_name || m.model_id}
                              </div>
                              <div className="text-xs text-neutral-500 truncate">
                                {m.provider_name}
                              </div>
                            </div>
                          </div>
                          <div className="flex items-center gap-1.5 shrink-0">
                            {m.is_multimodal && (
                              <span className="px-2 py-0.5 rounded-md bg-white/[0.08] text-[11px] text-neutral-300">
                                Текст и фото
                              </span>
                            )}
                            {m.loaded && (
                              <span className="px-2 py-0.5 rounded-md bg-white/[0.08] text-[11px] text-neutral-200">
                                Активна
                              </span>
                            )}
                          </div>
                        </label>
                      )
                    })}
                    </div>
                  </div>
                ) : (
                  <div className="h-full bg-white/[0.03] rounded-xl p-5 flex flex-col justify-center items-start gap-2.5">
                    <div className="text-sm font-medium text-white">
                      Модели не найдены
                    </div>
                    <p className="text-xs text-neutral-400 leading-relaxed max-w-md">
                      Нажмите «Установить и продолжить» ниже — агент сам установит Ollama и скачает подходящую модель.
                    </p>
                  </div>
                )}
              </div>

              <div className="h-[96px] mt-4 shrink-0">
                {showStep2Logs ? (
                  <div
                    aria-live="polite"
                    className="h-full bg-white/[0.03] rounded-xl px-4 py-3 overflow-y-auto scroll-dark space-y-1 animate-log-row"
                  >
                    {llmLogs.map((line, idx) => (
                      <div
                        key={idx}
                        className={`text-xs font-mono leading-relaxed ${
                          idx === llmLogs.length - 1 && isSettingUpLlm
                            ? 'text-white'
                            : 'text-neutral-400'
                        }`}
                      >
                        {line}
                      </div>
                    ))}
                    {llmSetupError && (
                      <div className="text-xs font-mono text-red-300/90" role="alert">
                        {llmSetupError}
                      </div>
                    )}
                    <div ref={llmLogsEndRef} />
                  </div>
                ) : scanData && scanData.models.length > 0 ? (
                  <div className="pt-1 space-y-1.5">
                    {scanData.auto_loaded_previous_model && (
                      <div className="text-xs text-neutral-400">
                        Ранее активная нейросеть автоматически загружена:{' '}
                        <span className="text-neutral-200">{scanData.auto_loaded_previous_model}</span>
                      </div>
                    )}
                    {selectedModelLoaded && (
                      <div className="text-xs text-neutral-400">
                        Выбранная нейросеть уже загружена в память — выполним проверочный запрос,
                        чтобы убедиться, что она работает.
                      </div>
                    )}
                    {!scanData.auto_loaded_previous_model && scanData.auto_started_provider && (
                      <div className="text-xs text-neutral-400">
                        Программа нейросети запущена автоматически — можно выбирать модель ниже.
                      </div>
                    )}
                    <div className="flex items-center justify-between text-xs text-neutral-500">
                      <span>Нужна другая модель?</span>
                      <button
                        type="button"
                        onClick={() => handleSetupLlm('install_ollama')}
                        disabled={isSettingUpLlm}
                        className="text-neutral-400 hover:text-white transition-colors cursor-pointer"
                      >
                        Установить Ollama автоматически
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>
            </div>
          )}

          {activeStep === 3 && (
            <div className="h-full flex flex-col">
              <div className="mb-4 shrink-0">
                <h1 className="text-xl font-medium tracking-tight text-white">
                  Загрузка резюме
                </h1>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 shrink-0">
                {(
                  [
                    {
                      lang: 'ru' as const,
                      label: 'Резюме на русском',
                      isProcessing: isProcessingRu,
                      isUploaded: hasRu,
                      inputRef: ruInputRef
                    },
                    {
                      lang: 'en' as const,
                      label: 'Резюме на английском',
                      isProcessing: isProcessingEn,
                      isUploaded: hasEn,
                      inputRef: enInputRef
                    }
                  ] as const
                ).map(({ lang, label, isProcessing, isUploaded, inputRef }) => (
                  <React.Fragment key={lang}>
                    <button
                      type="button"
                      disabled={isProcessingRu || isProcessingEn}
                      onClick={() => inputRef.current?.click()}
                      className={`h-14 px-5 rounded-xl flex flex-col items-center justify-center gap-0.5 text-sm font-medium transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-wait focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40 ${
                        isUploaded
                          ? 'bg-white/[0.12] hover:bg-white/[0.16] border border-white/30 text-white'
                          : 'bg-white/[0.04] hover:bg-white/[0.09] border border-white/15 text-neutral-100'
                      } ${isUploaded && step3Verify === 'checking' ? 'animate-soft-glow' : ''}`}
                    >
                      <span>{isProcessing ? 'Обработка...' : label}</span>
                      {!isProcessing && isUploaded && (
                        <span className="flex items-center gap-1 text-[11px] font-normal text-neutral-300 leading-tight">
                          {step3Verify === 'ok' && (
                            <svg
                              className="animate-check-in h-4 w-4 text-white drop-shadow-[0_0_6px_rgba(255,255,255,0.4)]"
                              viewBox="0 0 20 20"
                              fill="none"
                              aria-hidden="true"
                            >
                              <circle cx="10" cy="10" r="8.25" stroke="currentColor" strokeWidth="1.75" />
                              <path
                                d="M6.5 10.2l2.3 2.3 4.7-5"
                                stroke="currentColor"
                                strokeWidth="1.75"
                                strokeLinecap="round"
                                strokeLinejoin="round"
                              />
                            </svg>
                          )}
                          загружено
                        </span>
                      )}
                    </button>
                    <input
                      ref={inputRef}
                      type="file"
                      accept=".pdf,.doc,.docx"
                      tabIndex={-1}
                      disabled={isProcessingRu || isProcessingEn}
                      onChange={(e) => {
                        const f = e.target.files?.[0]
                        if (f) submitResumeUpload(lang, f)
                        e.target.value = ''
                      }}
                      className="sr-only"
                    />
                  </React.Fragment>
                ))}
              </div>

              <div className="mt-5 flex-1 min-h-0">
                {showStep3Logs && (
                  <div
                    aria-live="polite"
                    className="h-full bg-white/[0.03] rounded-xl p-4 overflow-y-auto scroll-dark font-mono text-xs leading-relaxed space-y-1 animate-log-row"
                  >
                    {resumeLogs.map((line, idx) => (
                      <div
                        key={idx}
                        className={
                          line.includes('Ошибка:')
                            ? 'text-red-300/90'
                            : line.includes('Готово') || line.includes('сохранён') || line.includes('обновлена')
                              ? 'text-white'
                              : 'text-neutral-400'
                        }
                      >
                        {line}
                      </div>
                    ))}
                    {resumeError && !resumeLogs.some((l) => l.includes(resumeError)) && (
                      <div className="text-red-300/90" role="alert">
                        {resumeError}
                      </div>
                    )}
                    <div ref={resumeLogsEndRef} />
                  </div>
                )}
              </div>
            </div>
          )}
        </div>

        <div className="pt-6 mt-4 flex items-center justify-between shrink-0">
          <button
            type="button"
            disabled={activeStep === 1 || isBusyAny}
            onClick={() => setActiveStep((s) => (s === 3 ? 2 : 1))}
            className={`h-10 px-4 rounded-xl text-sm font-medium transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40 ${
              activeStep === 1
                ? 'invisible pointer-events-none'
                : 'bg-white/[0.05] hover:bg-white/[0.1] text-neutral-300 hover:text-white disabled:opacity-40'
            }`}
          >
            Назад
          </button>

          <button
            type="button"
            disabled={primaryDisabled}
            onClick={handlePrimaryContinue}
            className="h-10 px-6 rounded-xl bg-white hover:bg-neutral-200 text-neutral-950 text-sm font-medium transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/50 focus-visible:ring-offset-2 focus-visible:ring-offset-[#09090b]"
          >
            {primaryLabel}
          </button>
        </div>
      </div>
    </main>
  )
}
