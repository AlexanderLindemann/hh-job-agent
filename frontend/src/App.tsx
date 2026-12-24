import { Fragment, useState, useEffect, useRef } from 'react'
import { PipelineOrchestrator, type Stage, type SubStage } from '@/components/PipelineOrchestrator'
import { DeferredDetailsPanel } from '@/components/DeferredDetailsPanel'
import { LiveTerminal, type LogEntry } from '@/components/LiveTerminal'
import { InterviewsModal, type BotInterview } from '@/components/InterviewsModal'
import { DailyStatsCarousel, type DayStat, type VacancyItem } from '@/components/DailyStatsCarousel'
import { LlmStatusWidget, type LlmDetailedStatus, type LlmActivity, type LlmCheckStage } from '@/components/LlmStatusWidget'
import { HorizontalWorkspaceLayout, type HorizontalWorkspaceLayoutHandle } from '@/components/HorizontalWorkspaceLayout'
import { LiveBrowserView, type BrowserLiveState } from '@/components/LiveBrowserView'
import { QuestionsAnswersView, type QaItem } from '@/components/QuestionsAnswersView'
import { InterviewsView } from '@/components/InterviewsView'
import { ConnectionStatusWidget } from '@/components/ConnectionStatusWidget'
import { RecurringErrorsWidget } from '@/components/RecurringErrorsWidget'
import { ResumeSummaryWidget } from '@/components/ResumeSummaryWidget'
import { ProfileSwitcherWidget } from '@/components/ProfileSwitcherWidget'
import { LanQrWidget } from '@/components/LanQrWidget'
import { OnboardingWizard, type OnboardingStatusPayload } from '@/components/OnboardingWizard'
import {
  AUTH_REQUIRED_EVENT,
  WEB_APP_VERSION,
  type BridgeHealthResult,
  type BridgeProbeState,
  apiFetch,
  compareVersions,
  isLocalOrigin,
  probeBridgeHealth,
  wsUrl
} from '@/lib/api'

type RightPanelView = 'logs' | 'qa' | 'interviews'

export default function App() {
  const [stages, setStages] = useState<Stage[]>([])
  const [isRunning, setIsRunning] = useState(false)
  const [currentStage, setCurrentStage] = useState<string | null>(null)
  const [stageStatuses, setStageStatuses] = useState<Record<string, string>>({})
  const [logs, setLogs] = useState<LogEntry[]>([])
  const [totalApplied, setTotalApplied] = useState(0)
  const [interviews, setInterviews] = useState<BotInterview[]>([])
  const [dailyStats, setDailyStats] = useState<DayStat[]>([])
  const [qaItems, setQaItems] = useState<QaItem[]>([])
  const [isInterviewsOpen, setIsInterviewsOpen] = useState(false)
  const [llmStatus, setLlmStatus] = useState<LlmDetailedStatus | null>(null)
  const [llmActivity, setLlmActivity] = useState<LlmActivity | null>(null)
  const [isCheckingLlm, setIsCheckingLlm] = useState(false)
  const [llmCheckStage, setLlmCheckStage] = useState<LlmCheckStage | null>(null)
  const [rightView, setRightView] = useState<RightPanelView>('logs')
  const [isConnected, setIsConnected] = useState(false)
  const [activeWorkspaceView, setActiveWorkspaceView] = useState<'stats' | 'browser'>('stats')
  const [browserState, setBrowserState] = useState<BrowserLiveState | null>(null)
  const [showShutdownConfirm, setShowShutdownConfirm] = useState(false)
  const [isShuttingDown, setIsShuttingDown] = useState(false)
  const [isShutdownComplete, setIsShutdownComplete] = useState(false)
  const [isStagesFlipped, setIsStagesFlipped] = useState(false)
  const [deferredRefreshTick, setDeferredRefreshTick] = useState(0)
  const [deferredCount, setDeferredCount] = useState(0)
  const [deferredSubstagesOrder, setDeferredSubstagesOrder] = useState<string[]>(['telegram', 'email', 'ats', 'failed'])
  const [bridgeState, setBridgeState] = useState<BridgeProbeState>(() =>
    isLocalOrigin() ? 'online' : 'checking'
  )
  const [bridgeError, setBridgeError] = useState<string | null>(null)
  const [bridgeGeneration, setBridgeGeneration] = useState(0)
  const [agentVersion, setAgentVersion] = useState<string | null>(null)
  const [agentCommit, setAgentCommit] = useState<string | null>(null)
  const [onboardingStatus, setOnboardingStatus] = useState<OnboardingStatusPayload | null>(null)
  const [onboardingChecked, setOnboardingChecked] = useState(false)
  const [onboardingActive, setOnboardingActive] = useState(true)
  const [isWizardManuallyOpen, setIsWizardManuallyOpen] = useState(false)
  const [wizardInitialStep, setWizardInitialStep] = useState<1 | 2 | 3 | undefined>(undefined)
  const [resumeRefreshTick, setResumeRefreshTick] = useState(0)

  const wsRef = useRef<WebSocket | null>(null)
  const layoutRef = useRef<HorizontalWorkspaceLayoutHandle | null>(null)
  const lastLogSeqRef = useRef<number>(0)

  const fetchOnboardingStatus = async (): Promise<OnboardingStatusPayload | null> => {
    try {
      const res = await apiFetch('/api/onboarding/status')
      if (!res.ok) {
        setOnboardingChecked(true)
        return null
      }
      const data: OnboardingStatusPayload = await res.json()
      setOnboardingStatus(data)
      setOnboardingChecked(true)
      if (data.needs_onboarding) {
        setOnboardingActive(true)
      }
      return data
    } catch {
      setOnboardingChecked(true)
      return null
    }
  }

  const verifyBridgeConnection = async (): Promise<BridgeHealthResult> => {
    const res = await probeBridgeHealth()
    setBridgeState(res.state)
    setBridgeError(res.error || null)
    if (res.version) setAgentVersion(res.version)
    if (res.commit) setAgentCommit(res.commit)
    if (res.state === 'online') {
      setBridgeGeneration((g) => g + 1)
    }
    return res
  }

  useEffect(() => {
    const onAuthRequired = () => {
      setBridgeState('auth_required')
    }
    window.addEventListener(AUTH_REQUIRED_EVENT, onAuthRequired)
    if (!isLocalOrigin()) {
      verifyBridgeConnection()
    }
    return () => {
      window.removeEventListener(AUTH_REQUIRED_EVENT, onAuthRequired)
    }
  }, [])

  useEffect(() => {
    if (isLocalOrigin() || bridgeState === 'online') return
    const timer = window.setInterval(() => {
      void verifyBridgeConnection()
    }, 3000)
    return () => window.clearInterval(timer)
  }, [bridgeState])

  const autoWakeAttemptedRef = useRef(false)
  const autoRestartDegradedRef = useRef(false)

  useEffect(() => {
    if (bridgeState === 'online') {
      autoRestartDegradedRef.current = false
    }
  }, [bridgeState])

  useEffect(() => {
    if (isLocalOrigin() || bridgeState !== 'offline' || autoWakeAttemptedRef.current) return
    autoWakeAttemptedRef.current = true
    const timer = window.setTimeout(() => {
      window.location.href = 'hhagent://start'
    }, 800)
    return () => window.clearTimeout(timer)
  }, [bridgeState])

  useEffect(() => {
    if (bridgeState !== 'degraded' || autoRestartDegradedRef.current) return
    autoRestartDegradedRef.current = true
    void (async () => {
      try {
        const res = await apiFetch('/api/restart_agent', { method: 'POST' })
        if (!res.ok && !isLocalOrigin()) {
          window.location.href = 'hhagent://restart'
        }
      } catch {
        if (!isLocalOrigin()) {
          window.location.href = 'hhagent://restart'
        }
      }
    })()
  }, [bridgeState])

  const handleReconnectClick = () => {
    if (isLocalOrigin()) {
      window.location.reload()
    } else if (bridgeState === 'degraded') {
      window.location.href = 'hhagent://restart'
    } else {
      window.location.href = 'hhagent://start'
    }
  }

  const applyStagesPayload = (payload: { stages?: Stage[]; deferred?: Stage | null }) => {
    if (!payload || !Array.isArray(payload.stages)) return
    const deferredStage = payload.deferred || payload.stages.find((s) => s.id === 'deferred')
    setStages(payload.stages.filter((s) => s.id !== 'deferred'))
    if (deferredStage) {
      if (typeof deferredStage.queue_count === 'number') {
        setDeferredCount(deferredStage.queue_count)
      }
      if (Array.isArray(deferredStage.substages) && deferredStage.substages.length > 0) {
        setDeferredSubstagesOrder(
          deferredStage.substages.map((sub) => sub.substage_id || sub.channel_type)
        )
      }
    }
  }

  useEffect(() => {
    if (bridgeState !== 'online') return

    apiFetch('/api/stages')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data) applyStagesPayload(data)
      })
      .catch((err) => console.error('Ошибка загрузки этапов:', err))

    apiFetch('/api/status')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!data) return
        setIsRunning(data.is_running || false)
        setCurrentStage(data.current_stage || null)
        setStageStatuses(data.stage_statuses || {})
        setTotalApplied(data.total_applications || 0)
        if (typeof data.agent_version === 'string' && data.agent_version.trim()) {
          setAgentVersion(data.agent_version.trim())
        }
        if (typeof data.agent_commit === 'string' && data.agent_commit.trim()) {
          setAgentCommit(data.agent_commit.trim())
        }
      })
      .catch((err) => console.error('Ошибка загрузки статуса:', err))

    apiFetch('/api/stats')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!data) return
        setInterviews(data.interviews || [])
        setDailyStats(data.daily_stats || [])
        if (data.deferred && typeof data.deferred.total === 'number') {
          setDeferredCount(data.deferred.total)
        }
      })
      .catch((err) => console.error('Ошибка загрузки статистики:', err))

    apiFetch('/api/qa')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data && Array.isArray(data.answers)) {
          setQaItems(data.answers)
        }
      })
      .catch((err) => console.warn('Ошибка загрузки Q&A:', err))

    apiFetch('/api/llm_status')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!data) return
        setLlmStatus(data)
        if (data.activity) setLlmActivity(data.activity)
      })
      .catch((err) => console.error('Ошибка загрузки статуса LLM:', err))

    fetchOnboardingStatus()
    checkLlmHealth(false)

    const stagesInterval = setInterval(() => {
      apiFetch('/api/stages')
        .then((res) => (res.ok ? res.json() : null))
        .then((data) => {
          if (data) applyStagesPayload(data)
        })
        .catch(() => {})
    }, 4000)

    return () => clearInterval(stagesInterval)
  }, [bridgeState, bridgeGeneration])

  useEffect(() => {
    if (bridgeState !== 'online') return
    let cancelled = false
    let reconnectTimer: number | null = null

    const connectWs = () => {
      if (cancelled) return
      const ws = new WebSocket(wsUrl('/ws'))
      wsRef.current = ws

      ws.onopen = () => {
        setIsConnected(true)
      }

      ws.onmessage = (event) => {
        try {
          const msg = JSON.parse(event.data)
          if (msg.type === 'init') {
            if (msg.logs) {
              setLogs(msg.logs)
              lastLogSeqRef.current = msg.logs.length
                ? (msg.logs[msg.logs.length - 1].seq ?? 0)
                : 0
            }
            if (typeof msg.is_running === 'boolean') setIsRunning(msg.is_running)
            if (msg.current_stage !== undefined) setCurrentStage(msg.current_stage)
            if (msg.stage_statuses) setStageStatuses(msg.stage_statuses)
            applyStagesPayload(msg)
            if (msg.daily_stats) setDailyStats(msg.daily_stats)
            if (typeof msg.total_applications === 'number') setTotalApplied(msg.total_applications)
            if (msg.interviews) setInterviews(msg.interviews)
            if (msg.qa_answers) setQaItems(msg.qa_answers)
            if (msg.llm_status) {
              setLlmStatus(msg.llm_status)
              if (msg.llm_status.activity) setLlmActivity(msg.llm_status.activity)
            }
            if (msg.browser_state) {
              setBrowserState(msg.browser_state)
            }
          } else if (msg.type === 'log') {
            setLogs((prev) => [...prev, msg])
            if (typeof msg.seq === 'number') lastLogSeqRef.current = msg.seq
            if (msg.text && (msg.text.includes('http://') || msg.text.includes('https://'))) {
              const match = msg.text.match(/(https?:\/\/[^\s\)\'\"]+)/)
              if (match && match[1]) {
                setBrowserState((prev) => ({
                  ...prev,
                  url: match[1],
                  action: msg.text.slice(0, 100),
                  platform: msg.stage || prev?.platform
                }))
              }
            }
          } else if (msg.type === 'status') {
            setIsRunning(msg.is_running)
            setCurrentStage(msg.current_stage)
            if (msg.stage_statuses) setStageStatuses(msg.stage_statuses)
          } else if (msg.type === 'stages') {
            if (msg.stages && Array.isArray(msg.stages)) {
              applyStagesPayload(msg)
              setDeferredRefreshTick((t) => t + 1)
            }
          } else if (msg.type === 'stats') {
            if (msg.daily_stats) setDailyStats(msg.daily_stats)
            if (typeof msg.total_applications === 'number') setTotalApplied(msg.total_applications)
            if (msg.interviews) setInterviews(msg.interviews)
            if (msg.deferred && typeof msg.deferred.total === 'number') {
              setDeferredCount(msg.deferred.total)
            }
            setDeferredRefreshTick((t) => t + 1)
          } else if (msg.type === 'llm_activity') {
            if (msg.activity) {
              setLlmActivity(msg.activity)
            }
          } else if (msg.type === 'browser_update' || msg.type === 'browser_frame') {
            setBrowserState((prev) => ({
              ...prev,
              url: msg.url || prev?.url,
              title: msg.title || prev?.title,
              company: msg.company || prev?.company,
              action: msg.action || prev?.action,
              frame: msg.frame || prev?.frame,
              screenshotUrl: msg.screenshot_url || prev?.screenshotUrl,
              score: msg.score !== undefined ? msg.score : prev?.score,
              platform: msg.platform || prev?.platform
            }))
          } else if (msg.type === 'logs_cleared') {
            setLogs([])
            lastLogSeqRef.current = 0
          }
        } catch (e) {
          console.error('Ошибка WebSocket:', e)
        }
      }

      ws.onclose = () => {
        setIsConnected(false)
        if (cancelled) return
        if (!isLocalOrigin()) {
          probeBridgeHealth().then((res) => {
            if (cancelled) return
            if (res.state !== 'online') {
              setBridgeState(res.state)
              setBridgeError(res.error || null)
            } else {
              reconnectTimer = window.setTimeout(connectWs, 3000)
            }
          })
        } else {
          reconnectTimer = window.setTimeout(connectWs, 3000)
        }
      }

      ws.onerror = () => {
        setIsConnected(false)
      }
    }

    connectWs()

    return () => {
      cancelled = true
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      if (wsRef.current) wsRef.current.close()
    }
  }, [bridgeState, bridgeGeneration])

  useEffect(() => {
    if (bridgeState !== 'online' || isConnected) return
    let cancelled = false
    let logsEndpointMissing = false

    const poll = async () => {
      if (!logsEndpointMissing) {
        try {
          const res = await apiFetch('/api/logs')
          if (res.status === 404) {
            logsEndpointMissing = true
          } else if (res.ok && !cancelled) {
            const data = await res.json()
            if (!cancelled && Array.isArray(data.logs)) {
              const serverLogs: LogEntry[] = data.logs
              if (serverLogs.length === 0) {
                setLogs([])
                lastLogSeqRef.current = 0
              } else {
                const lastSeq = serverLogs[serverLogs.length - 1].seq ?? serverLogs.length
                if (lastSeq < lastLogSeqRef.current) {
                  setLogs(serverLogs)
                  lastLogSeqRef.current = lastSeq
                } else {
                  const fresh = serverLogs.filter((l) => (l.seq ?? 0) > lastLogSeqRef.current)
                  if (fresh.length > 0) {
                    setLogs((prev) => [...prev, ...fresh])
                    lastLogSeqRef.current = lastSeq
                  }
                }
              }
            }
          }
        } catch {
        }
      }
      try {
        const res = await apiFetch('/api/status')
        if (!res.ok || cancelled) return
        const data = await res.json()
        if (cancelled) return
        setIsRunning(data.is_running || false)
        setCurrentStage(data.current_stage || null)
        setStageStatuses(data.stage_statuses || {})
        setTotalApplied(data.total_applications || 0)
        if (typeof data.agent_version === 'string' && data.agent_version.trim()) {
          setAgentVersion(data.agent_version.trim())
        }
        if (typeof data.agent_commit === 'string' && data.agent_commit.trim()) {
          setAgentCommit(data.agent_commit.trim())
        }
      } catch {
      }
    }

    void poll()
    const timer = window.setInterval(() => void poll(), 4000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [bridgeState, isConnected])

  const checkLlmHealth = async (deep: boolean = false, target?: 'text' | 'vision') => {
    setIsCheckingLlm(true)
    if (deep) {
      setLlmCheckStage({ stage: 'server', label: 'Связь с Bionic...', target })
    }
    try {
      if (deep) {
        const streamUrl = target
          ? `/api/check_llm_stream?target=${target}`
          : '/api/check_llm_stream'
        const res = await apiFetch(streamUrl)
        if (res.ok && res.body) {
          const reader = res.body.getReader()
          const decoder = new TextDecoder()
          let buffer = ''
          while (true) {
            const { value, done } = await reader.read()
            if (done) break
            buffer += decoder.decode(value, { stream: true })
            const lines = buffer.split('\n')
            buffer = lines.pop() ?? ''
            for (const rawLine of lines) {
              const line = rawLine.trim()
              if (!line) continue
              try {
                const evt = JSON.parse(line)
                if (evt.type === 'stage') {
                  setLlmCheckStage({ stage: evt.stage, label: evt.label, target })
                } else if (evt.type === 'result' && evt.data) {
                  setLlmStatus(evt.data)
                  if (evt.data.activity) {
                    setLlmActivity(evt.data.activity)
                  }
                }
              } catch {
              }
            }
          }
          return
        }
      }

      const url = target
        ? `/api/check_llm?deep=${deep}&target=${target}`
        : `/api/check_llm?deep=${deep}`
      const res = await apiFetch(url)
      const data = await res.json()
      setLlmStatus(data)
      if (data.activity) {
        setLlmActivity(data.activity)
      }
    } catch (e) {
      console.error('Ошибка проверки LLM:', e)
    } finally {
      setLlmCheckStage(null)
      setIsCheckingLlm(false)
    }
  }

  const handleToggleStage = (id: string) => {
    setStages((prev) => {
      const updated = prev.map((s) => (s.id === id ? { ...s, enabled: !s.enabled } : s))
      apiFetch('/api/stages/order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stages: updated })
      }).catch((e) => console.warn('Ошибка сохранения статуса этапов:', e))
      return updated
    })
  }

  const handleToggleAll = (enabled: boolean) => {
    setStages((prev) => {
      const updated = prev.map((s) => ({ ...s, enabled }))
      apiFetch('/api/stages/order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stages: updated })
      }).catch((e) => console.warn('Ошибка сохранения статуса этапов:', e))
      return updated
    })
  }

  const handleReorderStages = (newStages: Stage[]) => {
    setStages(newStages)
    apiFetch('/api/stages/order', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ stages: newStages })
    }).catch((e) => console.warn('Ошибка сохранения порядка этапов:', e))
  }

  const handleChangePeriod = (stageId: string, period: string) => {
    setStages((prev) => {
      const updated = prev.map((s) => (s.id === stageId ? { ...s, period } : s))
      apiFetch('/api/stages/order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stages: updated })
      }).catch((e) => console.warn('Ошибка сохранения периода этапа:', e))
      return updated
    })
  }

  const handleToggleSubstage = (parentStageId: string, substageId: string) => {
    setStages((prev) => {
      const updated = prev.map((s) => {
        if (s.id !== parentStageId || !s.substages) return s
        const updatedSubs = s.substages.map((sub) =>
          sub.id === substageId || sub.substage_id === substageId
            ? { ...sub, enabled: !sub.enabled }
            : sub
        )
        return { ...s, substages: updatedSubs }
      })
      apiFetch('/api/stages/order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stages: updated })
      }).catch((e) => console.warn('Ошибка сохранения статуса подэтапа:', e))
      return updated
    })
  }

  const handleReorderSubstages = (parentStageId: string, newSubstages: SubStage[]) => {
    setStages((prev) => {
      const updated = prev.map((s) => {
        if (s.id !== parentStageId) return s
        return { ...s, substages: newSubstages }
      })
      apiFetch('/api/stages/order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stages: updated })
      }).catch((e) => console.warn('Ошибка сохранения порядка подэтапов:', e))
      return updated
    })
  }

  const handleAddCustomStage = async (url: string) => {
    try {
      const res = await apiFetch('/api/stages/custom', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url })
      })
      if (res.ok) {
        const data = await res.json()
        if (data.stage) {
          setStages((prev) => [...prev, data.stage])
          setStageStatuses((prev) => ({ ...prev, [data.stage.id]: 'idle' }))
        }
      } else {
        const err = await res.json().catch(() => ({}))
        alert(`Не удалось добавить этап: ${err.detail || 'Ошибка сервера'}`)
      }
    } catch (e) {
      const localId = `custom_url_${Date.now()}`
      const localStage: Stage = {
        id: localId,
        name: url,
        url: url,
        platform: 'Прямой URL',
        description: `Отклик на вакансию по ссылке ${url}`,
        login_command: null,
        enabled: true,
        is_custom: true
      }
      setStages((prev) => [...prev, localStage])
      setStageStatuses((prev) => ({ ...prev, [localId]: 'idle' }))
    }
  }

  const handleSendTerminalInput = (text: string) => {
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      try {
        wsRef.current.send(JSON.stringify({ type: 'input', text }))
      } catch (e) {
        console.warn('WS send input failed:', e)
      }
    }

    apiFetch('/api/terminal/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ input: text })
    }).catch((err) => console.error('Ошибка отправки ввода в терминал:', err))
  }

  const handleDeleteStage = async (stageId: string) => {
    setStages((prev) => prev.filter((s) => s.id !== stageId))
    setStageStatuses((prev) => {
      const next = { ...prev }
      delete next[stageId]
      return next
    })
    try {
      await apiFetch(`/api/stages/custom/${stageId}`, {
        method: 'DELETE'
      })
    } catch (e) {
      console.warn('Ошибка удаления этапа:', e)
    }
  }

  const handleAddTelegramSubstage = async (channel: string) => {
    try {
      const res = await apiFetch('/api/stages/telegram/substage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ channel })
      })
      if (res.ok) {
        const fetchRes = await apiFetch('/api/stages')
        if (fetchRes.ok) {
          const data = await fetchRes.json()
          applyStagesPayload(data)
        }
      } else {
        const err = await res.json().catch(() => ({}))
        alert(`Не удалось добавить канал: ${err.detail || 'Ошибка сервера'}`)
      }
    } catch (e) {
      console.warn('Ошибка добавления канала Telegram:', e)
      alert('Не удалось добавить канал: сервер недоступен. Проверьте, что Job Agent Studio запущен.')
    }
  }

  const handleDeleteSubstage = async (parentStageId: string, substageId: string) => {
    if (parentStageId === 'telegram') {
      try {
        await apiFetch(`/api/stages/telegram/substage/${substageId}`, {
          method: 'DELETE'
        })
        const fetchRes = await apiFetch('/api/stages')
        if (fetchRes.ok) {
          const data = await fetchRes.json()
          applyStagesPayload(data)
        }
      } catch (e) {
        console.warn('Ошибка удаления канала Telegram:', e)
      }
    }
  }

  const handleRunPipeline = async () => {
    if (isRunning) return
    const activeStages = stages.filter((s) => s.enabled).map((s) => s.id)
    if (activeStages.length === 0) {
      alert('Выберите хотя бы один этап для запуска!')
      return
    }

    try {
      const res = await apiFetch('/api/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stages: activeStages })
      })
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        alert(`Ошибка запуска: ${data.detail || res.statusText || 'Сервер отклонил запрос'}`)
      }
    } catch (err) {
      alert(`Ошибка запуска: локальный сервер недоступен (${err}). Убедитесь, что сервер запущен.`)
    }
  }

  const handleRunSingle = async (stageId: string) => {
    if (isRunning) return
    try {
      const res = await apiFetch('/api/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ single_stage: stageId })
      })
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        alert(`Ошибка запуска этапа ${stageId}: ${data.detail || res.statusText || 'Сервер отклонил запрос'}`)
      }
    } catch (err) {
      alert(`Ошибка запуска этапа ${stageId}: локальный сервер недоступен (${err})`)
    }
  }

  const handleLogin = async (stageId: string) => {
    if (isRunning) return
    try {
      const res = await apiFetch('/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stage_id: stageId })
      })
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        alert(`Ошибка авторизации: ${data.detail || res.statusText || 'Сервер отклонил запрос'}`)
      }
    } catch (err) {
      alert(`Ошибка авторизации: локальный сервер недоступен (${err})`)
    }
  }

  const handleStop = async () => {
    try {
      await apiFetch('/api/stop', { method: 'POST' })
    } catch (err) {
      console.error('Ошибка остановки:', err)
    }
  }

  const handleOpenShutdownDialog = () => {
    setShowShutdownConfirm(true)
  }

  const handleExecuteShutdown = async () => {
    setIsShuttingDown(true)
    try {
      await apiFetch('/api/shutdown', { method: 'POST' })
    } catch {
    }
    setIsShutdownComplete(true)
    setShowShutdownConfirm(false)
    window.close()
  }

  const handleManualApply = async (url: string, platform: string, vacancy: VacancyItem) => {
    const res = await apiFetch('/api/vacancies/mark_manual', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url,
        title: vacancy.title,
        company: vacancy.company,
        platform,
        date: vacancy.date_time ? vacancy.date_time.slice(0, 10) : undefined
      })
    })
    if (!res.ok) {
      const data = await res.json().catch(() => ({}))
      throw new Error(data.detail || 'Ошибка сохранения')
    }
    const data = await res.json()
    if (data.daily_stats) {
      setDailyStats(data.daily_stats)
    }
    if (typeof data.total_applied === 'number') {
      setTotalApplied(data.total_applied)
    }
  }

  const handleVacancyLogSelect = (v: VacancyItem, platform: string) => {
    const timestamp = v.time || new Date().toLocaleTimeString()
    const logParts = [
      `=== ЛОГИ ВАКАНСИИ [${platform}] ===`,
      `Вакансия: ${v.title}`,
      `Компания: ${v.company}`,
      `URL: ${v.url}`,
      `Оценка: ${v.score || '-'}`,
      `Язык: ${v.lang || '-'}`,
      `Статус: ${v.status || (v.is_successful ? 'УСПЕШНО' : 'ОТКЛОНЕНО')}`,
      v.reason ? `Причина: ${v.reason}` : '',
      v.verdict ? `Размышления / Вердикт нейросети:\n${v.verdict}` : '',
      v.details ? `Детали выполнения шагов:\n${v.details}` : '',
      v.cover_letter ? `Сопроводительное письмо:\n${v.cover_letter}` : ''
    ].filter(Boolean).join('\n')

    const logEntry: LogEntry = {
      type: 'log',
      text: logParts,
      level: v.is_successful ? 'success' : v.is_error ? 'error' : 'info',
      timestamp: timestamp,
      stage: platform
    }
    setLogs((prev) => [...prev, logEntry])
    layoutRef.current?.scrollToLogs?.()
  }

  const isDeferredRunning =
    currentStage === 'deferred' || Boolean(currentStage && currentStage.startsWith('deferred_'))

  const showOnboardingWizard =
    !isShutdownComplete &&
    (bridgeState !== 'online' || isWizardManuallyOpen || onboardingActive)
  const showMainApp =
    !isShutdownComplete &&
    bridgeState === 'online' &&
    onboardingChecked &&
    !onboardingActive &&
    !isWizardManuallyOpen

  const hasWebVersion = Boolean(WEB_APP_VERSION)
  const isAgentOutdated =
    hasWebVersion &&
    (!agentVersion || compareVersions(agentVersion, WEB_APP_VERSION) < 0)
  const versionTooltip = isAgentOutdated
    ? agentVersion
      ? `Установлен агент v${agentVersion}${agentCommit ? ` (${agentCommit})` : ''}, последняя версия: v${WEB_APP_VERSION}. Перезагрузите страницу для автообновления.`
      : `Установлена старая сборка агента (не передаёт версию), последняя версия: v${WEB_APP_VERSION}. Перезагрузите страницу для обновления.`
    : `Установлена последняя версия агента v${agentVersion || WEB_APP_VERSION}${agentCommit ? ` (${agentCommit})` : ''}`

  return (
    <div className="h-[100dvh] w-screen bg-[#09090b] text-neutral-100 font-sans p-3 sm:p-5 lg:p-7 flex flex-col overflow-hidden">
      {showMainApp && (
        <Fragment key={bridgeGeneration}>
      <header className="relative z-40 flex flex-wrap lg:flex-nowrap items-center justify-between gap-2 lg:gap-4 pb-4 lg:pb-5 shrink-0 min-w-0">
        <div className="order-1 flex flex-col shrink-0">
          <h1 className="font-bold text-lg lg:text-2xl leading-none tracking-tight text-white uppercase whitespace-nowrap">
            JOB AGENT
          </h1>
          {(agentVersion || WEB_APP_VERSION) && (
            <div
              className="mt-1 flex items-center gap-1.5 text-[10px] font-mono leading-none tracking-wide whitespace-nowrap"
              title={versionTooltip}
            >
              <span
                className={
                  isAgentOutdated
                    ? 'inline-block w-1.5 h-1.5 rounded-full bg-amber-400 shrink-0'
                    : 'inline-block w-1.5 h-1.5 rounded-full bg-emerald-400 shrink-0'
                }
              />
              {isAgentOutdated ? (
                <span className="text-amber-300">
                  {agentVersion ? `v${agentVersion}` : 'устарел'} → v{WEB_APP_VERSION}
                </span>
              ) : (
                <span className="text-neutral-400">
                  v{agentVersion || WEB_APP_VERSION}
                  {agentCommit ? <span className="text-neutral-600 ml-1">({agentCommit})</span> : null}
                </span>
              )}
            </div>
          )}
        </div>

        <div className="order-3 lg:order-2 flex flex-nowrap items-center gap-1.5 lg:gap-3 min-w-0 lg:overflow-x-clip w-full lg:w-auto lg:flex-1">
          <ConnectionStatusWidget
            isConnected={isConnected}
            online={bridgeState === 'online'}
            onReconnect={handleReconnectClick}
          />

          <LlmStatusWidget
            status={llmStatus}
            activity={llmActivity}
            onRefresh={checkLlmHealth}
            isChecking={isCheckingLlm}
            checkStage={llmCheckStage}
          />
        </div>

        <div className="order-2 lg:order-3 flex flex-wrap items-center justify-end gap-1 sm:gap-2 max-w-full min-w-0 lg:shrink-0 ml-auto lg:ml-2">
          <LanQrWidget />
          <ResumeSummaryWidget
            refreshTrigger={bridgeGeneration + resumeRefreshTick}
            onOpenResumeSetup={() => {
              fetchOnboardingStatus()
              setWizardInitialStep(3)
              setIsWizardManuallyOpen(true)
            }}
            onSummaryUpdated={async () => {
              try {
                const res = await apiFetch('/api/qa')
                if (res.ok) {
                  const data = await res.json()
                  if (data && Array.isArray(data.answers)) {
                    setQaItems(data.answers)
                  }
                }
              } catch {
              }
            }}
          />
          <RecurringErrorsWidget isRunning={isRunning} />
          <ProfileSwitcherWidget
            isRunning={isRunning}
            refreshTrigger={bridgeGeneration + resumeRefreshTick}
            onProfileSwitched={async (_profileId, needsOnboarding) => {
              await fetchOnboardingStatus()
              setWizardInitialStep(undefined)
              setIsWizardManuallyOpen(false)
              setOnboardingActive(needsOnboarding)
              setResumeRefreshTick((t) => t + 1)
              setBridgeGeneration((g) => g + 1)
            }}
          />
          <button
            type="button"
            onClick={handleOpenShutdownDialog}
            className="h-[30px] px-2 sm:px-3.5 text-[10px] sm:text-xs font-bold uppercase tracking-wider text-neutral-300 hover:text-white bg-neutral-900 hover:bg-neutral-800 border border-neutral-800 hover:border-neutral-700 transition-colors cursor-pointer whitespace-nowrap"
          >
            Завершить
          </button>
        </div>
      </header>

      <main className="w-full flex-1 min-h-0 pt-2 lg:pt-3 overflow-hidden">
        <HorizontalWorkspaceLayout
          ref={layoutRef}
          activeView={activeWorkspaceView}
          onViewChange={setActiveWorkspaceView}
          isRunning={isRunning}
          isBrowserActive={isRunning || Boolean(browserState?.url) || Boolean(browserState?.frame)}
          statsPanel={
            <div className="w-full h-full flex flex-col min-h-0 overflow-hidden gap-4">
              <div className="shrink-0">
                <DailyStatsCarousel
                  stats={dailyStats}
                  onVacancyLogSelect={handleVacancyLogSelect}
                  onManualApply={handleManualApply}
                  totalApplied={totalApplied}
                />
              </div>

              <div className="shrink-0">
                {isRunning ? (
                  <button
                    type="button"
                    onClick={handleStop}
                    className="w-full py-2.5 bg-neutral-200 hover:bg-white text-neutral-950 text-xs font-bold uppercase tracking-wider transition-colors cursor-pointer rounded-none"
                  >
                    Остановить
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleRunPipeline}
                    className="w-full py-2.5 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider transition-colors cursor-pointer rounded-none shadow"
                  >
                    Запустить выбранные ({stages.filter((s) => s.enabled).length})
                  </button>
                )}
              </div>

              <div className="flex-1 min-h-0 perspective-1400">
                <div
                  className={`relative w-full h-full transition-transform duration-500 transform-style-3d flip-card-motion ${
                    isStagesFlipped ? 'rotate-y-180' : 'rotate-y-0'
                  }`}
                >
                  <div
                    className={`absolute inset-0 backface-hidden rotate-y-0 ${
                      isStagesFlipped ? 'pointer-events-none' : 'pointer-events-auto'
                    }`}
                    aria-hidden={isStagesFlipped}
                    {...(isStagesFlipped ? { inert: true } : {})}
                  >
                    <PipelineOrchestrator
                      stages={stages}
                      onReorder={handleReorderStages}
                      onToggle={handleToggleStage}
                      onToggleAll={handleToggleAll}
                      onRunSingle={handleRunSingle}
                      onLogin={handleLogin}
                      onAddCustomStage={handleAddCustomStage}
                      onDeleteStage={handleDeleteStage}
                      onChangePeriod={handleChangePeriod}
                      onToggleSubstage={handleToggleSubstage}
                      onReorderSubstages={handleReorderSubstages}
                      onAddTelegramSubstage={handleAddTelegramSubstage}
                      onDeleteSubstage={handleDeleteSubstage}
                      onOpenDeferredDetails={() => setIsStagesFlipped(true)}
                      deferredCount={deferredCount}
                      isDeferredRunning={isDeferredRunning}
                      currentStage={currentStage}
                      stageStatuses={stageStatuses}
                      isRunning={isRunning}
                    />
                  </div>

                  <div
                    className={`absolute inset-0 backface-hidden rotate-y-180 ${
                      isStagesFlipped ? 'pointer-events-auto' : 'pointer-events-none'
                    }`}
                    aria-hidden={!isStagesFlipped}
                    {...(!isStagesFlipped ? { inert: true } : {})}
                  >
                    <DeferredDetailsPanel
                      isFlipped={isStagesFlipped}
                      onBack={() => setIsStagesFlipped(false)}
                      onRunSingle={handleRunSingle}
                      onStatsUpdate={(updatedDailyStats, updatedTotal) => {
                        setDailyStats(updatedDailyStats)
                        if (typeof updatedTotal === 'number') {
                          setTotalApplied(updatedTotal)
                        }
                      }}
                      onCountChange={setDeferredCount}
                      deferredCount={deferredCount}
                      isDeferredRunning={isDeferredRunning}
                      isRunning={isRunning}
                      currentStage={currentStage}
                      substagesOrder={deferredSubstagesOrder}
                      refreshTrigger={deferredRefreshTick}
                    />
                  </div>
                </div>
              </div>
            </div>
          }
          logsPanel={
            <div className="w-full flex flex-col h-full min-h-0 space-y-1.5 overflow-hidden">
              <div className="w-full flex items-center justify-center bg-neutral-900 px-1 py-0.5 shrink-0 min-h-[34px] h-[34px]">
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => setRightView('logs')}
                    className={`px-3 py-1 text-xs font-semibold rounded-none transition-colors cursor-pointer ${
                      rightView === 'logs'
                        ? 'bg-white text-neutral-950 font-bold shadow'
                        : 'bg-transparent text-neutral-400 hover:text-white'
                    }`}
                  >
                    Логи
                  </button>
                  <button
                    type="button"
                    onClick={() => setRightView('qa')}
                    className={`px-3 py-1 text-xs font-semibold rounded-none transition-colors cursor-pointer ${
                      rightView === 'qa'
                        ? 'bg-white text-neutral-950 font-bold shadow'
                        : 'bg-transparent text-neutral-400 hover:text-white'
                    }`}
                  >
                    Вопросы и ответы
                  </button>
                  <button
                    type="button"
                    onClick={() => setRightView('interviews')}
                    className={`px-3 py-1 text-xs font-semibold rounded-none transition-colors cursor-pointer flex items-center gap-1.5 ${
                      rightView === 'interviews'
                        ? 'bg-white text-neutral-950 font-bold shadow'
                        : 'bg-transparent text-neutral-400 hover:text-white'
                    }`}
                  >
                    <span>Интервью</span>
                    {interviews.length > 0 && (
                      <span
                        className={`px-1.5 py-0.2 text-[10px] font-mono font-bold ${
                          rightView === 'interviews'
                            ? 'bg-neutral-900 text-white'
                            : 'bg-neutral-800 text-neutral-300'
                        }`}
                      >
                        {interviews.length}
                      </span>
                    )}
                  </button>
                </div>
              </div>

              <div className="w-full flex-1 min-h-0 h-full overflow-hidden">
                {rightView === 'logs' ? (
                  <LiveTerminal
                    logs={logs}
                    stages={stages}
                    onClear={() => {
                      void apiFetch('/api/logs/clear', { method: 'POST' }).catch(() => {})
                      setLogs([])
                      lastLogSeqRef.current = 0
                    }}
                    isRunning={isRunning}
                    currentStage={currentStage}
                    onSendInput={handleSendTerminalInput}
                  />
                ) : rightView === 'qa' ? (
                  <QuestionsAnswersView
                    initialItems={qaItems}
                    onUpdateItems={setQaItems}
                  />
                ) : (
                  <InterviewsView
                    interviews={interviews}
                    onUpdateInterviews={setInterviews}
                  />
                )}
              </div>
            </div>
          }
          browserPanel={
            <LiveBrowserView
              isRunning={isRunning}
              currentStage={currentStage}
              browserState={browserState}
            />
          }
        />
      </main>
        </Fragment>
      )}

      <InterviewsModal
        interviews={interviews}
        isOpen={isInterviewsOpen}
        onClose={() => setIsInterviewsOpen(false)}
      />

      {showShutdownConfirm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70">
          <div className="bg-neutral-900 border border-neutral-800 p-6 max-w-sm w-full mx-4 shadow-2xl">
            <div className="text-sm text-neutral-100 font-medium text-center mb-6">
              Вы действительно хотите завершить?
            </div>
            <div className="flex items-center justify-center gap-3">
              <button
                type="button"
                onClick={() => setShowShutdownConfirm(false)}
                className="px-5 py-2 text-xs font-bold uppercase tracking-wider text-neutral-300 hover:text-white bg-neutral-800 hover:bg-neutral-700 transition-colors cursor-pointer"
              >
                Нет
              </button>
              <button
                type="button"
                onClick={handleExecuteShutdown}
                disabled={isShuttingDown}
                className="px-5 py-2 text-xs font-bold uppercase tracking-wider text-white bg-red-700 hover:bg-red-600 transition-colors cursor-pointer"
              >
                {isShuttingDown ? 'Завершение...' : 'Да'}
              </button>
            </div>
          </div>
        </div>
      )}

      {showOnboardingWizard && (
        <OnboardingWizard
          bridgeState={bridgeState}
          bridgeError={bridgeError}
          onboardingStatus={onboardingStatus}
          isManualOpen={isWizardManuallyOpen}
          initialStep={wizardInitialStep}
          onRetryBridge={verifyBridgeConnection}
          onRefreshOnboarding={async () => {
            setResumeRefreshTick((t) => t + 1)
            return fetchOnboardingStatus()
          }}
          onComplete={async () => {
            try {
              const res = await apiFetch('/api/qa')
              if (res.ok) {
                const data = await res.json()
                if (data && Array.isArray(data.answers)) {
                  setQaItems(data.answers)
                }
              }
            } catch {
            }
            setIsWizardManuallyOpen(false)
            setWizardInitialStep(undefined)
            setOnboardingActive(false)
            setResumeRefreshTick((t) => t + 1)
            setBridgeGeneration((g) => g + 1)
          }}
          onClose={() => {
            setIsWizardManuallyOpen(false)
            setWizardInitialStep(undefined)
            setOnboardingActive(false)
            setResumeRefreshTick((t) => t + 1)
            setBridgeGeneration((g) => g + 1)
          }}
        />
      )}

      {isShutdownComplete && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-neutral-950 text-neutral-300">
          <div className="text-center space-y-2 p-6">
            <div className="text-base font-bold uppercase tracking-wider text-white">
              Работа завершена
            </div>
            <div className="text-xs text-neutral-400">
              Все процессы остановлены, память освобождена. Теперь можно закрыть окно.
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
