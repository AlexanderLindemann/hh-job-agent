import React, { useState, useEffect, useRef } from 'react'
import { Server, AlertTriangle, Copy, RotateCcw, Loader2 } from 'lucide-react'
import { apiFetch, getDisplayServerAddress, probeBridgeHealth } from '@/lib/api'

export interface DiagnosticsData {
  status: string
  pid: number
  port: number
  python: string
  python_version: string
  uptime_seconds: number
  frontend_build_time: string | null
  launch_logs: string[]
  recent_server_errors: string[]
}

interface ConnectionStatusWidgetProps {
  isConnected: boolean
  online: boolean
  onReconnect?: () => void
}

export const ConnectionStatusWidget: React.FC<ConnectionStatusWidgetProps> = ({
  isConnected,
  online,
  onReconnect
}) => {
  const [isOpen, setIsOpen] = useState(false)
  const [data, setData] = useState<DiagnosticsData | null>(null)
  const [isProbing, setIsProbing] = useState(false)
  const [connectionFailed, setConnectionFailed] = useState(false)
  const [reconnectLog, setReconnectLog] = useState<string[]>([])
  const [isLogDialogOpen, setIsLogDialogOpen] = useState(false)
  const [copyFeedback, setCopyFeedback] = useState(false)
  const [isRestarting, setIsRestarting] = useState(false)
  const [restartStatus, setRestartStatus] = useState<'success' | 'error' | null>(null)
  const containerRef = useRef<HTMLDivElement>(null)
  const logDialogRef = useRef<HTMLDialogElement>(null)
  const probeStopRef = useRef(false)

  const fetchDiagnostics = async () => {
    try {
      const res = await apiFetch('/api/diagnostics')
      if (res.ok) {
        const json = await res.json()
        setData(json)
      }
    } catch {
    }
  }

  useEffect(() => {
    fetchDiagnostics()
  }, [])

  useEffect(() => {
    if (online || isConnected) {
      probeStopRef.current = true
      setIsProbing(false)
      setConnectionFailed(false)
    }
  }, [online, isConnected])

  useEffect(() => {
    return () => {
      probeStopRef.current = true
    }
  }, [])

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
      fetchDiagnostics()
      document.addEventListener('mousedown', handleOutsideClick)
      document.addEventListener('keydown', handleKeyDown)
    }
    return () => {
      document.removeEventListener('mousedown', handleOutsideClick)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [isOpen])

  useEffect(() => {
    const dlg = logDialogRef.current
    if (!dlg) return
    if (isLogDialogOpen) {
      if (!dlg.open) dlg.showModal()
    } else if (dlg.open) {
      dlg.close()
    }
  }, [isLogDialogOpen])

  const handleResumeConnection = async (e: React.MouseEvent) => {
    e.stopPropagation()
    if (online || isProbing) return
    setIsProbing(true)
    setConnectionFailed(false)
    probeStopRef.current = false

    const entries: string[] = []
    const push = (msg: string) => {
      entries.push(`[${new Date().toLocaleTimeString('ru-RU')}] ${msg}`)
      setReconnectLog([...entries])
    }

    push(`Адрес компьютера: ${getDisplayServerAddress()}`)

    let outcome: 'online' | 'auth' | 'failed' = 'failed'
    let agentWoken = false
    for (let attempt = 1; attempt <= 8; attempt++) {
      if (probeStopRef.current) return
      try {
        const res = await probeBridgeHealth()
        if (probeStopRef.current) return
        if (res.state === 'online') {
          push('Сервер отвечает — соединение установлено')
          outcome = 'online'
          break
        }
        if (res.state === 'auth_required') {
          push('Сервер доступен — выполняется автоматическая авторизация через агента (hhagent://pair)...')
          window.location.href = 'hhagent://pair'
          outcome = 'auth'
          break
        }
        if (res.state === 'degraded') {
          if (!agentWoken) {
            agentWoken = true
            push(`Сервер ответил с ошибкой (${res.error || 'degraded'}) — автоматический перезапуск агента...`)
            const restartRes = await apiFetch('/api/restart_agent', { method: 'POST' }).catch(() => null)
            if (!restartRes || !restartRes.ok) {
              window.location.href = 'hhagent://restart'
            }
          } else {
            push(`Попытка ${attempt}: ожидание восстановления агента...`)
          }
          if (probeStopRef.current) return
          await new Promise((r) => setTimeout(r, 2000))
          continue
        }
        if (!agentWoken) {
          agentWoken = true
          push('Сервер недоступен — пробуждение агента на компьютере (hhagent://start)...')
          onReconnect?.()
          push('Команда пробуждения отправлена. Ожидание ответа сервера — страница не перезагружается.')
        } else {
          push(`Попытка ${attempt}: сервер недоступен${res.error ? ` — ${res.error}` : ''}`)
        }
      } catch (err) {
        if (!agentWoken) {
          agentWoken = true
          push('Сервер недоступен — пробуждение агента на компьютере (hhagent://start)...')
          onReconnect?.()
          push('Команда пробуждения отправлена. Ожидание ответа сервера — страница не перезагружается.')
        } else {
          push(`Попытка ${attempt}: ошибка опроса — ${err instanceof Error ? err.message : String(err)}`)
        }
      }
      if (probeStopRef.current) return
      await new Promise((r) => setTimeout(r, 2000))
    }

    setIsProbing(false)
    if (outcome === 'online') {
      setConnectionFailed(false)
    } else {
      push('Итог: подключение не установлено.')
      push('Возможные причины: агент не запущен на компьютере; обработчик hhagent:// не зарегистрирован (переустановите агент); брандмауэр блокирует порт 8000.')
      setConnectionFailed(true)
    }
  }

  const handleRestartAgent = async (e: React.MouseEvent) => {
    e.stopPropagation()
    if (isRestarting || !online) return
    setIsRestarting(true)
    setRestartStatus(null)

    try {
      const res = await apiFetch('/api/restart_agent', { method: 'POST' })
      if (!res.ok) {
        setIsRestarting(false)
        setRestartStatus('error')
        return
      }
    } catch {
      // Сервер завершается — обрыв запроса ожидаем при перезапуске
    }

    // Ждём возврата сервера с новым PID (рестарт занимает ~2–5 с)
    let recovered = false
    for (let attempt = 1; attempt <= 12; attempt++) {
      await new Promise((r) => setTimeout(r, 1500))
      const probe = await probeBridgeHealth()
      if (probe.state === 'online') {
        recovered = true
        break
      }
    }

    setIsRestarting(false)
    setRestartStatus(recovered ? 'success' : 'error')
    fetchDiagnostics()
    if (recovered) {
      setTimeout(() => setRestartStatus(null), 5000)
    }
  }

  const handleCopyLog = async () => {
    try {
      await navigator.clipboard.writeText(reconnectLog.join('\n'))
      setCopyFeedback(true)
      setTimeout(() => setCopyFeedback(false), 1500)
    } catch {
    }
  }

  const renderDot = (ready: boolean, onWhiteBg: boolean = false) => {
    if (!ready) {
      return (
        <span className="relative flex h-2 w-2 shrink-0">
          <span
            className={`animate-ping absolute inline-flex h-full w-full rounded-full opacity-75 ${
              onWhiteBg ? 'bg-neutral-900' : 'bg-neutral-400'
            }`}
          />
          <span
            className={`relative inline-flex rounded-full h-2 w-2 ${
              onWhiteBg ? 'bg-neutral-950' : 'bg-neutral-500 animate-pulse'
            }`}
          />
        </span>
      )
    }
    if (onWhiteBg) {
      return (
        <span
          className="h-2 w-2 rounded-full inline-block shrink-0 bg-neutral-950"
        />
      )
    }
    return (
      <span
        className="h-2 w-2 rounded-full inline-block shrink-0 bg-white"
      />
    )
  }

  const formatUptime = (sec?: number) => {
    if (!sec) return '—'
    const m = Math.floor(sec / 60)
    const s = Math.floor(sec % 60)
    return `${m}м ${s}с`
  }

  const lastLaunchEvent = data?.launch_logs && data.launch_logs.length > 0
    ? data.launch_logs[data.launch_logs.length - 1]
    : null

  return (
    <div
      className={`relative w-auto lg:w-[260px] shrink-0 ${isOpen ? 'shadow-2xl z-50' : ''}`}
      ref={containerRef}
    >
      <button
        type="button"
        title="Подключение к компьютеру"
        aria-expanded={isOpen}
        onClick={() => setIsOpen((prev) => !prev)}
        className={`w-full h-8 flex items-center justify-between gap-1.5 lg:gap-0 px-2 lg:px-3 text-[11px] lg:text-xs font-mono font-semibold rounded-none cursor-pointer select-none transition-colors ${
          isOpen
            ? 'bg-white text-neutral-950'
            : 'bg-neutral-900 text-neutral-300 hover:bg-neutral-800'
        }`}
      >
        <div className="hidden lg:flex items-center gap-1.5 min-w-0">
          <Server className={`w-3.5 h-3.5 shrink-0 ${isOpen ? 'text-neutral-950' : 'text-neutral-400'}`} />
          <span className="truncate">{getDisplayServerAddress().split(':')[0]}:{data?.port || getDisplayServerAddress().split(':')[1] || 8000}</span>
        </div>

        <span className={`hidden lg:inline shrink-0 ${isOpen ? 'text-neutral-300' : 'text-neutral-700'}`}>|</span>

        <div className="flex items-center gap-1.5 shrink-0">
          <span>{online ? 'ОНЛАЙН' : 'ОФЛАЙН'}</span>
          {renderDot(online, isOpen)}
        </div>
      </button>

      <div
        className={`absolute top-full left-0 w-[260px] lg:w-full max-w-[calc(100vw-1.25rem)] mt-0 bg-white text-neutral-950 p-3 pt-2.5 z-50 text-xs font-mono rounded-none shadow-2xl transition-[opacity,transform] duration-150 ease-out ${
          isOpen
            ? 'opacity-100 translate-y-0 pointer-events-auto'
            : 'opacity-0 -translate-y-1 pointer-events-none'
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="space-y-1.5 pb-2">
          <div className="flex items-center justify-between gap-2">
            <span className="text-neutral-500 shrink-0">Сервер:</span>
            <div className="flex items-center gap-1.5 min-w-0">
              <span className="text-neutral-950 font-bold truncate">{getDisplayServerAddress().split(':')[0]}:{data?.port || getDisplayServerAddress().split(':')[1] || 8000}</span>
              <span className="text-neutral-400 text-[10px] shrink-0">PID {data?.pid || '—'}</span>
            </div>
          </div>

          <div className="flex items-center justify-between gap-2">
            <span className="text-neutral-500 shrink-0">Канал связи:</span>
            <div className="flex items-center gap-1.5 min-w-0">
              <span className="text-neutral-950 font-bold truncate">{isConnected ? 'WS Активен' : online ? 'HTTP-опрос (WS недоступен)' : 'Разрыв связи'}</span>
              {renderDot(isConnected, true)}
            </div>
          </div>

          <div className="flex items-center justify-between">
            <span className="text-neutral-500">Время работы:</span>
            <span className="text-neutral-950 font-bold">{formatUptime(data?.uptime_seconds)}</span>
          </div>
        </div>

        <div className="py-2 border-t border-neutral-100 space-y-1 text-[11px]">
          <div className="flex justify-between">
            <span className="text-neutral-500">Python:</span>
            <span className="text-neutral-950 font-bold">v{data?.python_version || '—'} (.venv)</span>
          </div>

          <div className="flex justify-between">
            <span className="text-neutral-500">Сборка UI:</span>
            <span className="text-neutral-950 font-bold">
              {data?.frontend_build_time ? data.frontend_build_time.split(' ')[1] : 'Актуальна'}
              <span className="text-neutral-400 font-normal text-[10px] ml-1">
                {data?.frontend_build_time ? `(${data.frontend_build_time.split(' ')[0]})` : ''}
              </span>
            </span>
          </div>

          <div className="flex justify-between">
            <span className="text-neutral-500">Кэш браузера:</span>
            <span className="text-neutral-800 font-semibold text-[10px]">No-Cache (активен)</span>
          </div>

          <div className="pt-1 text-[10px] text-neutral-500 h-[16px] truncate" title={lastLaunchEvent || ''}>
            {lastLaunchEvent ? (
              <span>{lastLaunchEvent}</span>
            ) : (
              <span className="text-neutral-400">Система готова</span>
            )}
          </div>
        </div>

        {isRestarting && (
          <div className="pt-1 text-[10px] text-neutral-600 font-semibold">Перезапуск агента — ожидание сервера...</div>
        )}
        {!isRestarting && restartStatus === 'success' && (
          <div className="pt-1 text-[10px] text-emerald-700 font-semibold">Агент перезапущен — изменения кода применены</div>
        )}
        {!isRestarting && restartStatus === 'error' && (
          <div className="pt-1 text-[10px] text-red-600 font-semibold">Сервер не ответил после перезапуска</div>
        )}

        <div className="pt-2 flex items-center gap-1.5">
          <button
            type="button"
            onClick={handleRestartAgent}
            disabled={isRestarting || !online}
            title="Перезапустить агента на компьютере (пересобрать UI и применить последние изменения кода)"
            aria-label="Перезапустить агента"
            className="w-7 h-7 shrink-0 flex items-center justify-center bg-neutral-100 hover:bg-neutral-200 text-neutral-900 transition-colors rounded-none cursor-pointer select-none disabled:opacity-50 disabled:cursor-default"
          >
            {isRestarting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <RotateCcw className="w-3.5 h-3.5" />}
          </button>
          {connectionFailed && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                setIsLogDialogOpen(true)
              }}
              title="Журнал: почему не удалось подключиться"
              aria-label="Открыть журнал подключения"
              className="w-7 h-7 shrink-0 flex items-center justify-center bg-neutral-100 hover:bg-neutral-200 text-amber-600 transition-colors rounded-none cursor-pointer select-none"
            >
              <AlertTriangle className="w-3.5 h-3.5" />
            </button>
          )}
          <button
            type="button"
            onClick={handleResumeConnection}
            disabled={isConnected || isProbing}
            className="flex-1 h-7 flex items-center justify-center bg-neutral-900 hover:bg-neutral-800 text-white transition-colors text-[11px] font-bold text-center rounded-none disabled:opacity-50 disabled:cursor-default select-none cursor-pointer"
            title="Возобновить соединение с компьютером"
          >
            {isConnected ? 'Соединение активно' : isProbing ? 'Подключение...' : 'Возобновить соединение'}
          </button>
        </div>
      </div>

      <dialog
        ref={logDialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-label="Журнал подключения"
        onClose={() => setIsLogDialogOpen(false)}
        onClick={(e) => {
          if (e.target === logDialogRef.current) {
            setIsLogDialogOpen(false)
          }
        }}
        className="p-0 bg-[#0c0c0f] text-neutral-100 rounded-2xl border border-white/25 shadow-[0_24px_64px_rgba(0,0,0,0.85)] m-auto outline-none overflow-hidden w-[min(90vw,420px)]"
      >
        <div className="p-4 flex flex-col gap-3">
          <div className="max-h-[50vh] overflow-y-auto font-mono text-[11px] leading-relaxed text-neutral-300 whitespace-pre-wrap break-words">
            {reconnectLog.length > 0 ? reconnectLog.join('\n') : 'Журнал пуст'}
          </div>
          <button
            type="button"
            onClick={handleCopyLog}
            className="self-end h-7 px-3 flex items-center gap-1.5 bg-white/10 hover:bg-white/20 text-neutral-100 text-[11px] font-semibold transition-colors cursor-pointer select-none"
          >
            <Copy className="w-3 h-3" />
            {copyFeedback ? 'Скопировано' : 'Скопировать'}
          </button>
        </div>
      </dialog>
    </div>
  )
}