import React, { useState } from 'react'
import { Server, KeyRound, RefreshCw, Terminal, Copy, Check, ExternalLink } from 'lucide-react'
import {
  type BridgeProbeState,
  DEFAULT_LOCAL_API_BASE,
  getApiBase,
  getBridgeToken,
  setBridgeToken,
  setCustomApiBase
} from '@/lib/api'

interface LocalBridgeOverlayProps {
  bridgeState: BridgeProbeState
  errorMessage?: string | null
  onRetry: (customBase?: string, token?: string) => Promise<void>
}

export const LocalBridgeOverlay: React.FC<LocalBridgeOverlayProps> = ({
  bridgeState,
  errorMessage,
  onRetry
}) => {
  const [apiBaseInput, setApiBaseInput] = useState(() => getApiBase() || DEFAULT_LOCAL_API_BASE)
  const [tokenInput, setTokenInput] = useState(() => getBridgeToken())
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [copiedCmd, setCopiedCmd] = useState(false)

  const bridgeCommand = 'python app_server.py --bridge'

  const handleConnect = async (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    if (isSubmitting) return
    setIsSubmitting(true)
    try {
      setCustomApiBase(apiBaseInput)
      setBridgeToken(tokenInput)
      await onRetry(apiBaseInput, tokenInput)
    } finally {
      setIsSubmitting(false)
    }
  }

  const handleCopyCommand = async () => {
    try {
      await navigator.clipboard.writeText(bridgeCommand)
      setCopiedCmd(true)
      setTimeout(() => setCopiedCmd(false), 1800)
    } catch {
      // ignore clipboard errors
    }
  }

  const isAuthMode = bridgeState === 'auth_required'

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-neutral-950/95 backdrop-blur-sm p-4">
      <div className="w-full max-w-lg bg-neutral-900 border border-neutral-800 shadow-2xl p-6 space-y-5 font-sans">
        <div className="flex items-start gap-3">
          <div className="w-10 h-10 bg-neutral-950 border border-neutral-800 flex items-center justify-center shrink-0">
            {isAuthMode ? (
              <KeyRound className="w-5 h-5 text-amber-400" />
            ) : (
              <Server className="w-5 h-5 text-neutral-300" />
            )}
          </div>
          <div className="min-w-0 flex-1">
            <h2 className="text-sm font-bold uppercase tracking-wider text-white">
              {isAuthMode
                ? 'Требуется ключ подключения (Bridge Token)'
                : bridgeState === 'checking'
                  ? 'Подключение к локальному компьютеру...'
                  : 'Локальный агент не подключён'}
            </h2>
            <p className="text-xs text-neutral-400 mt-1 leading-relaxed">
              {isAuthMode
                ? 'Локальный агент найден, но для запросов с внешнего сайта нужен Bridge Token (выводится в терминале при запуске app_server.py и хранится в .bridge_token).'
                : 'Сайт работает в браузере, но браузеры, профили сессий, база SQLite и локальная нейросеть запускаются на вашем компьютере.'}
            </p>
          </div>
        </div>

        <form onSubmit={handleConnect} className="space-y-3">
          <div>
            <label className="block text-[11px] font-mono uppercase tracking-wider text-neutral-400 mb-1">
              Адрес локального сервера
            </label>
            <input
              type="text"
              value={apiBaseInput}
              onChange={(e) => setApiBaseInput(e.target.value)}
              placeholder={DEFAULT_LOCAL_API_BASE}
              className="w-full h-9 px-3 bg-neutral-950 border border-neutral-800 focus:border-neutral-500 outline-none text-xs font-mono text-white"
            />
          </div>

          <div>
            <label className="block text-[11px] font-mono uppercase tracking-wider text-neutral-400 mb-1">
              Bridge Token {isAuthMode ? '(обязательно)' : '(если требуется)'}
            </label>
            <input
              type="password"
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder="Вставьте токен из терминала или .bridge_token"
              className="w-full h-9 px-3 bg-neutral-950 border border-neutral-800 focus:border-neutral-500 outline-none text-xs font-mono text-white"
            />
          </div>

          {errorMessage && bridgeState === 'offline' && (
            <div className="text-[11px] font-mono text-neutral-400 bg-neutral-950 border border-neutral-800 px-3 py-2 break-all">
              Статус: {errorMessage}
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 pt-1">
            <button
              type="submit"
              disabled={isSubmitting}
              className="h-9 px-4 bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-bold uppercase tracking-wider flex items-center gap-2 transition-colors cursor-pointer disabled:opacity-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isSubmitting ? 'animate-spin' : ''}`} />
              <span>{isAuthMode ? 'Подключить' : 'Повторить подключение'}</span>
            </button>

            {!isAuthMode && (
              <a
                href="hhagent://start"
                className="h-9 px-3.5 bg-neutral-800 hover:bg-neutral-700 text-neutral-100 text-xs font-semibold flex items-center gap-1.5 transition-colors"
                title="Запустить локальный агент, если обработчик hhagent:// уже зарегистрирован"
              >
                <ExternalLink className="w-3.5 h-3.5" />
                <span>Запустить агент</span>
              </a>
            )}
          </div>
        </form>

        {!isAuthMode && (
          <div className="border-t border-neutral-800 pt-4 space-y-2">
            <div className="flex items-center gap-1.5 text-[11px] font-mono text-neutral-400">
              <Terminal className="w-3.5 h-3.5" />
              <span>Локальный запуск на вашем компьютере:</span>
            </div>
            <div className="flex items-center justify-between gap-2 bg-neutral-950 border border-neutral-800 px-3 py-2">
              <code className="text-xs font-mono text-emerald-400 truncate select-all">
                {bridgeCommand}
              </code>
              <button
                type="button"
                onClick={handleCopyCommand}
                className="p-1 text-neutral-400 hover:text-white transition-colors shrink-0 cursor-pointer"
                title="Копировать команду"
              >
                {copiedCmd ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
              </button>
            </div>
            <p className="text-[11px] text-neutral-500 leading-relaxed">
              Если вы открыли сайт в Chrome и видите запрос разрешения доступа к локальной сети — нажмите «Разрешить».
            </p>
          </div>
        )}
      </div>
    </div>
  )
}
