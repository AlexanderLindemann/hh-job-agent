import React, { useState, useEffect, useRef } from 'react'
import { Server } from 'lucide-react'
import { apiFetch, getDisplayServerAddress } from '@/lib/api'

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
  onShutdown?: () => void
  onOpenWizard?: () => void
  /** Будит локального агента (hhagent://start) — вызывается при клике по плашке ОФЛАЙН. */
  onReconnect?: () => void
}

export const ConnectionStatusWidget: React.FC<ConnectionStatusWidgetProps> = ({
  isConnected,
  onShutdown,
  onOpenWizard,
  onReconnect
}) => {
  const [isOpen, setIsOpen] = useState(false)
  const [data, setData] = useState<DiagnosticsData | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [isRebuilding, setIsRebuilding] = useState(false)
  const [statusMessage, setStatusMessage] = useState<string | null>(null)
  const containerRef = useRef<HTMLDivElement>(null)

  const fetchDiagnostics = async () => {
    setIsLoading(true)
    try {
      const res = await apiFetch('/api/diagnostics')
      if (res.ok) {
        const json = await res.json()
        setData(json)
      }
    } catch {
      // Игнорируем сетевые ошибки при падении сервера
    } finally {
      setIsLoading(false)
    }
  }

  useEffect(() => {
    fetchDiagnostics()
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

  const handleRebuildFrontend = async (e: React.MouseEvent) => {
    e.stopPropagation()
    if (isRebuilding) return
    setIsRebuilding(true)
    setStatusMessage('Сборка интерфейса...')
    try {
      const res = await apiFetch('/api/rebuild_frontend', { method: 'POST' })
      const resJson = await res.json()
      if (resJson.status === 'success') {
        setStatusMessage('Готово! Перезагрузка...')
        setTimeout(() => {
          window.location.reload()
        }, 600)
      } else {
        setStatusMessage(`Ошибка сборки: ${resJson.output || resJson.detail || 'сбой'}`)
      }
    } catch (err) {
      setStatusMessage(`Ошибка запроса: ${String(err)}`)
    } finally {
      setIsRebuilding(false)
    }
  }

  const handleForceReload = (e: React.MouseEvent) => {
    e.stopPropagation()
    window.location.reload()
  }

  const handlePoll = (e: React.MouseEvent) => {
    e.stopPropagation()
    fetchDiagnostics()
  }

  const handleShutdownClick = async (e: React.MouseEvent) => {
    e.stopPropagation()
    if (onShutdown) {
      onShutdown()
      return
    }
    if (!confirm('Выключить сервер Studio и завершить приложение?')) return
    try {
      await apiFetch('/api/shutdown', { method: 'POST' })
    } catch {
      // Игнорируем сетевые ошибки, так как сервер завершается немедленно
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
      className={`relative w-auto lg:w-[245px] shrink-0 ${isOpen ? 'shadow-2xl z-50' : ''}`}
      ref={containerRef}
    >
      {/* Кнопка-плашка сервера: офлайн — будит агента, онлайн — открывает диагностику */}
      <button
        type="button"
        title={!isConnected ? 'Агент офлайн — нажмите, чтобы запустить его и подключиться' : undefined}
        onClick={() => {
          if (!isConnected && onReconnect) {
            onReconnect()
            return
          }
          setIsOpen((prev) => !prev)
        }}
        className={`w-full h-8 flex items-center justify-between gap-1.5 lg:gap-0 px-2 lg:px-3 text-[11px] lg:text-xs font-mono font-semibold rounded-none cursor-pointer select-none transition-colors ${
          isOpen
            ? 'bg-white text-neutral-950'
            : 'bg-neutral-900 text-neutral-300 hover:bg-neutral-800'
        }`}
      >
        {/* Левая часть: хост и порт (на мобильных скрывается, остаётся только статус) */}
        <div className="hidden lg:flex items-center gap-1.5 min-w-0">
          <Server className={`w-3.5 h-3.5 shrink-0 ${isOpen ? 'text-neutral-950' : 'text-neutral-400'}`} />
          <span className="truncate">{getDisplayServerAddress().split(':')[0]}:{data?.port || getDisplayServerAddress().split(':')[1] || 8000}</span>
        </div>

        <span className={`hidden lg:inline shrink-0 ${isOpen ? 'text-neutral-300' : 'text-neutral-700'}`}>|</span>

        {/* Правая часть: статус подключения */}
        <div className="flex items-center gap-1.5 shrink-0">
          <span>{isConnected ? 'ОНЛАЙН' : 'ОФЛАЙН'}</span>
          {renderDot(isConnected, isOpen)}
        </div>
      </button>

      {/* Выпадающее меню сервера */}
      <div
        className={`absolute top-full left-0 min-w-[260px] lg:w-full max-w-[calc(100vw-1.25rem)] mt-0 bg-white text-neutral-950 p-3 pt-2.5 z-50 text-xs font-mono rounded-none shadow-2xl transition-[opacity,transform] duration-150 ease-out ${
          isOpen
            ? 'opacity-100 translate-y-0 pointer-events-auto'
            : 'opacity-0 -translate-y-1 pointer-events-none'
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Сетевой статус и сервер */}
        <div className="space-y-1.5 pb-2">
          <div className="flex items-center justify-between">
            <span className="text-neutral-500">Сервер:</span>
            <div className="flex items-center gap-1.5">
              <span className="text-neutral-950 font-bold">{getDisplayServerAddress().split(':')[0]}:{data?.port || getDisplayServerAddress().split(':')[1] || 8000}</span>
              <span className="text-neutral-400 text-[10px]">PID {data?.pid || '—'}</span>
            </div>
          </div>

          <div className="flex items-center justify-between">
            <span className="text-neutral-500">Канал связи:</span>
            <div className="flex items-center gap-1.5">
              <span className="text-neutral-950 font-bold">{isConnected ? 'WS Активен' : 'Разрыв связи'}</span>
              {renderDot(isConnected, true)}
            </div>
          </div>

          <div className="flex items-center justify-between">
            <span className="text-neutral-500">Время работы:</span>
            <span className="text-neutral-950 font-bold">{formatUptime(data?.uptime_seconds)}</span>
          </div>
        </div>

        {/* Среда и сборка UI */}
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

          {/* Последнее событие запуска или ошибка */}
          <div className="pt-1 text-[10px] text-neutral-500 h-[16px] truncate" title={lastLaunchEvent || ''}>
            {statusMessage ? (
              <span className="text-neutral-900 font-semibold">{statusMessage}</span>
            ) : lastLaunchEvent ? (
              <span>{lastLaunchEvent}</span>
            ) : (
              <span className="text-neutral-400">Система готова</span>
            )}
          </div>
        </div>

        {/* Кнопки действий */}
        <div className="grid grid-cols-2 gap-1.5 pt-2">
          <button
            type="button"
            onClick={handlePoll}
            disabled={isLoading}
            className="h-7 flex items-center justify-center bg-neutral-100 hover:bg-neutral-200 text-neutral-800 transition-colors text-[11px] font-semibold text-center rounded-none disabled:opacity-50 select-none cursor-pointer"
            title="Опросить статус сервера"
          >
            {isLoading ? 'Опрос...' : 'Опрос'}
          </button>

          <button
            type="button"
            onClick={handleForceReload}
            className="h-7 flex items-center justify-center bg-neutral-100 hover:bg-neutral-200 text-neutral-800 transition-colors text-[11px] font-semibold text-center rounded-none select-none cursor-pointer"
            title="Перезагрузить страницу (сброс кэша)"
          >
            Обновить UI
          </button>

          <button
            type="button"
            onClick={handleRebuildFrontend}
            disabled={isRebuilding}
            className="h-7 flex items-center justify-center bg-neutral-900 hover:bg-neutral-800 text-white transition-colors text-[11px] font-bold text-center rounded-none disabled:opacity-50 select-none cursor-pointer"
            title="Скомпилировать исходники UI через npm run build"
          >
            {isRebuilding ? 'Сборка...' : 'Сборка UI'}
          </button>

          <button
            type="button"
            onClick={handleShutdownClick}
            className="h-7 flex items-center justify-center bg-neutral-100 hover:bg-red-50 text-neutral-700 hover:text-red-700 border border-transparent hover:border-red-200 transition-colors text-[11px] font-semibold text-center rounded-none select-none cursor-pointer"
            title="Остановить сервер и выключить приложение"
          >
            Выйти
          </button>

          {onOpenWizard && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                setIsOpen(false)
                onOpenWizard()
              }}
              className="col-span-2 h-7 flex items-center justify-center bg-neutral-100 hover:bg-neutral-200 text-neutral-900 transition-colors text-[11px] font-semibold text-center rounded-none select-none cursor-pointer"
              title="Открыть мастер настройки (нейросеть, резюме, Q&A)"
            >
              Мастер настройки
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
