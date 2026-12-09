import React, { useState, useEffect, useRef, useCallback } from 'react'
import { AlertTriangle, Copy, Check, RefreshCw, ExternalLink, X, CheckCircle2, Clock3, ShieldCheck } from 'lucide-react'
import { apiFetch } from '@/lib/api'

export interface RecurringErrorItem {
  id: number
  error_signature: string
  platform: string
  source_file: string
  function_name: string
  human_summary?: string
  occurrence_count: number
  regression_count?: number
  fix_attempts?: number
  resolved_at?: string
  first_seen_at: string
  last_seen_at: string
  last_error_message: string
  sample_urls: string[]
  last_dom_snapshot?: Record<string, unknown>
  prompt: string
}

export interface VerifyingErrorItem {
  error_signature: string
  platform: string
  source_file: string
  function_name: string
  human_summary?: string
  last_error_message: string
  status: 'verifying' | 'verified' | string
  resolved_at: string
  fix_attempts: number
  resolution_note?: string
  hours_since_resolved: number
  runs_since_resolved: number
  verify_target_hours: number
  verify_target_runs: number
}

interface RecurringErrorsResponse {
  total: number
  verifying_count?: number
  verified_count?: number
  min_occurrences: number
  report_path: string
  full_report_markdown: string
  items: RecurringErrorItem[]
  verifying_items?: VerifyingErrorItem[]
}

function formatShortTime(isoStr?: string): string {
  if (!isoStr) return ''
  try {
    const d = new Date(isoStr)
    if (Number.isNaN(d.getTime())) return isoStr.slice(0, 16)
    return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' }) +
      ' · ' +
      d.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' })
  } catch {
    return ''
  }
}

async function copyTextSafely(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // Fallback below
  }
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  } catch {
    return false
  }
}

export const RecurringErrorsWidget: React.FC<{ isRunning?: boolean }> = ({ isRunning }) => {
  const [isOpen, setIsOpen] = useState(false)
  const [data, setData] = useState<RecurringErrorsResponse | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [selectedItem, setSelectedItem] = useState<RecurringErrorItem | null>(null)
  const [copiedId, setCopiedId] = useState<string | null>(null)
  const [resolutionNote, setResolutionNote] = useState('')
  const [resolveError, setResolveError] = useState<string | null>(null)
  const [isResolving, setIsResolving] = useState(false)

  const containerRef = useRef<HTMLDivElement>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)

  const fetchErrors = useCallback(async () => {
    setIsLoading(true)
    try {
      const res = await apiFetch('/api/recurring_errors?min_count=2')
      if (res.ok) {
        const json: RecurringErrorsResponse = await res.json()
        setData(json)
      }
    } catch {
      // Игнорируем сетевые ошибки опроса
    } finally {
      setIsLoading(false)
    }
  }, [])

  useEffect(() => {
    fetchErrors()
    const interval = setInterval(fetchErrors, isRunning ? 10000 : 25000)
    return () => clearInterval(interval)
  }, [fetchErrors, isRunning])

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
      fetchErrors()
      document.addEventListener('mousedown', handleOutsideClick)
      document.addEventListener('keydown', handleKeyDown)
    }
    return () => {
      document.removeEventListener('mousedown', handleOutsideClick)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [isOpen, fetchErrors])

  useEffect(() => {
    const dlg = dialogRef.current
    if (!dlg) return
    if (selectedItem) {
      if (!dlg.open) {
        dlg.showModal()
      }
    } else if (dlg.open) {
      dlg.close()
    }
  }, [selectedItem])

  // Fallback light-dismiss для WebKit/браузеров без native closedby="any"
  useEffect(() => {
    const dlg = dialogRef.current
    if (!dlg || 'closedBy' in HTMLDialogElement.prototype) return
    const handleBackdropClick = (event: MouseEvent) => {
      if (event.target !== dlg) return
      const rect = dlg.getBoundingClientRect()
      const inside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width
      if (!inside) {
        dlg.close()
      }
    }
    dlg.addEventListener('click', handleBackdropClick)
    return () => dlg.removeEventListener('click', handleBackdropClick)
  }, [])

  const items = data?.items || []
  const verifyingItems = data?.verifying_items || []
  const count = items.length

  const handleOpenDetails = (item: RecurringErrorItem) => {
    setIsOpen(false)
    setCopiedId(null)
    setResolutionNote('')
    setResolveError(null)
    setSelectedItem(item)
  }

  const handleCopy = async (text: string, key: string) => {
    if (!text) return
    const ok = await copyTextSafely(text)
    if (ok) {
      setCopiedId(key)
      setTimeout(() => {
        setCopiedId((prev) => (prev === key ? null : prev))
      }, 2000)
    }
  }

  const handleResolve = async (sig: string) => {
    if (!sig || isResolving) return
    const cleanedNote = resolutionNote.replace(/^FIX_SUMMARY\s*:?\s*/i, '').trim()
    if (cleanedNote.length < 10) {
      setResolveError('Вставьте текст FIX_SUMMARY от нейросети (минимум 10 символов), чтобы система запомнила правку.')
      return
    }
    setResolveError(null)
    setIsResolving(true)
    try {
      const res = await apiFetch('/api/recurring_errors/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ error_signature: sig, resolution_note: cleanedNote })
      })
      if (res.ok) {
        const json = await res.json()
        setData(json)
        setResolutionNote('')
        setSelectedItem(null)
      } else {
        const err = await res.json().catch(() => ({}))
        setResolveError(err?.detail || 'Не удалось сохранить отчёт о правке')
      }
    } finally {
      setIsResolving(false)
    }
  }

  const handleDismissVerified = async (sig: string) => {
    if (!sig) return
    try {
      const res = await apiFetch('/api/recurring_errors/dismiss', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ error_signature: sig })
      })
      if (res.ok) {
        const json = await res.json()
        setData(json)
      }
    } catch {
      // ignore
    }
  }

  const activePrompt = selectedItem?.prompt || ''

  return (
    <div className={`relative shrink-0 ${isOpen ? 'z-50' : ''}`} ref={containerRef}>
      {/* Красная кнопка с треугольником с восклицательным знаком левее "Завершить" */}
      <button
        type="button"
        onClick={() => setIsOpen((prev) => !prev)}
        aria-expanded={isOpen}
        title={
          count > 0
            ? `Повторяющиеся ошибки (${count}) — нажмите, чтобы скопировать промпт для LLM`
            : verifyingItems.length > 0
              ? `Контроль правок (${verifyingItems.length})`
              : 'Повторяющихся ошибок не обнаружено'
        }
        className={`h-[30px] px-2 sm:px-2.5 flex items-center gap-1 sm:gap-1.5 text-[11px] sm:text-xs font-mono font-bold rounded-none border transition-colors cursor-pointer select-none whitespace-nowrap ${
          isOpen
            ? 'bg-white text-red-700 border-white shadow-2xl'
            : count > 0
              ? 'bg-red-700 hover:bg-red-600 text-white border-red-500'
              : 'bg-red-950/90 hover:bg-red-900 text-red-300 border-red-800/80'
        }`}
      >
        <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
        {count > 0 && <span className="leading-none">{count}</span>}
      </button>

      {/* Выпадающее меню (стиль как у плашек "Нейронная сеть") */}
      <div
        className={`absolute top-full right-0 w-[420px] max-w-[92vw] mt-0 bg-white text-neutral-950 p-3 pt-2.5 z-50 text-xs font-mono rounded-none shadow-2xl border border-neutral-200 transition-[opacity,transform] duration-150 ease-out ${
          isOpen
            ? 'opacity-100 translate-y-0 pointer-events-auto'
            : 'opacity-0 -translate-y-1 pointer-events-none'
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="pb-2 border-b border-neutral-100 flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <AlertTriangle className="w-3.5 h-3.5 text-red-600 shrink-0" />
            <span className="font-bold text-neutral-950 truncate">
              Повторяющиеся сбои
            </span>
            <span className="px-1.5 py-0.5 text-[10px] font-bold bg-red-100 text-red-700 shrink-0">
              {count}
            </span>
          </div>

          <button
            type="button"
            onClick={() => fetchErrors()}
            disabled={isLoading}
            title="Обновить список сбоев"
            className="p-1 text-neutral-500 hover:text-neutral-950 hover:bg-neutral-100 transition-colors cursor-pointer disabled:opacity-40"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoading ? 'animate-spin' : ''}`} />
          </button>
        </div>

        <div className="py-2 max-h-80 overflow-y-auto scroll-light space-y-2">
          {count === 0 ? (
            <div className="py-3 px-2 text-center text-[11px] text-neutral-500 leading-relaxed">
              Активных повторяющихся сбоев нет.
            </div>
          ) : (
            items.map((item) => {
              const isCopied = copiedId === `row_${item.error_signature}`
              const hasReg = (item.regression_count || 0) > 0
              return (
                <div
                  key={item.error_signature}
                  onClick={() => handleOpenDetails(item)}
                  className={`p-2 border transition-colors cursor-pointer ${
                    hasReg
                      ? 'bg-red-50/70 hover:bg-red-50 border-red-300'
                      : 'bg-neutral-50 hover:bg-red-50/50 border-neutral-200 hover:border-red-300'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2 mb-1">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="px-1.5 py-0.5 text-[10px] font-bold uppercase bg-neutral-900 text-white shrink-0">
                        {item.platform || 'app'}
                      </span>
                      {hasReg && (
                        <span className="px-1.5 py-0.5 text-[10px] font-bold uppercase bg-amber-500 text-neutral-950 shrink-0">
                          РЕГРЕССИЯ
                        </span>
                      )}
                      <span className="font-bold text-neutral-950 truncate text-[11px]">
                        {item.function_name || item.source_file || 'Сбой'}
                      </span>
                    </div>
                    <span className="px-1.5 py-0.5 text-[10px] font-bold bg-red-600 text-white shrink-0">
                      ×{item.occurrence_count}
                    </span>
                  </div>

                  <div className="text-[11px] text-neutral-800 line-clamp-2 leading-snug">
                    {item.human_summary || item.last_error_message || item.error_signature}
                  </div>

                  <div className="flex items-center justify-between gap-2 mt-2 pt-1.5 border-t border-neutral-200/70">
                    <span className="text-[10px] text-neutral-400">
                      {formatShortTime(item.last_seen_at)}
                    </span>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation()
                          handleCopy(item.prompt, `row_${item.error_signature}`)
                        }}
                        className="px-2 py-0.5 text-[10px] font-bold bg-neutral-900 hover:bg-neutral-800 text-white transition-colors cursor-pointer inline-flex items-center gap-1"
                        title="Скопировать промпт по инциденту"
                      >
                        {isCopied ? <Check className="w-3 h-3" /> : <Copy className="w-3 h-3" />}
                        <span>{isCopied ? 'Скопировано' : 'Копировать'}</span>
                      </button>
                      <span className="text-[10px] text-red-700 font-semibold">
                        Детали →
                      </span>
                    </div>
                  </div>
                </div>
              )
            })
          )}

          {/* Блок контроля уже исправленных инцидентов */}
          {verifyingItems.length > 0 && (
            <div className="pt-2 border-t border-neutral-200 space-y-1.5">
              <div className="text-[10px] uppercase font-bold text-neutral-400 tracking-wider">
                Контроль после правок
              </div>
              {verifyingItems.map((v) => {
                const isVerified = v.status === 'verified'
                return (
                  <div
                    key={v.error_signature}
                    className={`p-2 border text-[11px] ${
                      isVerified
                        ? 'bg-emerald-50/70 border-emerald-300 text-emerald-950'
                        : 'bg-neutral-50 border-neutral-200 text-neutral-800'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5 min-w-0">
                        {isVerified ? (
                          <ShieldCheck className="w-3.5 h-3.5 text-emerald-700 shrink-0" />
                        ) : (
                          <Clock3 className="w-3.5 h-3.5 text-neutral-500 shrink-0" />
                        )}
                        <span className="font-bold truncate">
                          {v.platform || 'app'} · {v.function_name || 'фикс'}
                        </span>
                      </div>
                      <div className="flex items-center gap-1 shrink-0">
                        <span
                          className={`px-1.5 py-0.5 text-[10px] font-bold ${
                            isVerified
                              ? 'bg-emerald-700 text-white'
                              : 'bg-neutral-200 text-neutral-700'
                          }`}
                        >
                          {isVerified ? 'Подтверждено ✓' : 'На проверке'}
                        </span>
                        {isVerified && (
                          <button
                            type="button"
                            onClick={() => handleDismissVerified(v.error_signature)}
                            title="Скрыть подтверждённую запись"
                            className="p-0.5 text-emerald-700 hover:text-emerald-950 cursor-pointer"
                          >
                            <X className="w-3 h-3" />
                          </button>
                        )}
                      </div>
                    </div>
                    <div className="text-[10px] mt-1 text-neutral-600 leading-snug">
                      {isVerified
                        ? `Правки корректны: за ${v.hours_since_resolved} ч (${v.runs_since_resolved} откликов) таких ошибок не было.`
                        : `Без сбоев: ${v.hours_since_resolved} / ${v.verify_target_hours} ч · откликов: ${v.runs_since_resolved} / ${v.verify_target_runs}`}
                    </div>
                    {v.resolution_note && (
                      <div className="text-[10px] mt-1 text-neutral-500 line-clamp-2 border-t border-neutral-200/70 pt-1">
                        Правка: {v.resolution_note}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </div>

        {count > 0 && (
          <div className="flex items-center gap-1.5 pt-2 border-t border-neutral-100">
            <button
              type="button"
              onClick={() => handleCopy(data?.full_report_markdown || '', 'all_report')}
              className="flex-1 h-7 flex items-center justify-center gap-1.5 bg-neutral-900 hover:bg-neutral-800 text-white transition-colors text-[11px] font-bold rounded-none cursor-pointer"
            >
              {copiedId === 'all_report' ? (
                <>
                  <Check className="w-3.5 h-3.5" />
                  <span>Весь отчёт скопирован</span>
                </>
              ) : (
                <>
                  <Copy className="w-3.5 h-3.5" />
                  <span>Копировать весь отчёт ({count})</span>
                </>
              )}
            </button>
          </div>
        )}
      </div>

      {/* Нативное модальное окно полного промпта и диагностики сбоя */}
      <dialog
        ref={dialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-labelledby="recurring-error-dialog-title"
        onClose={() => setSelectedItem(null)}
        className="p-0 bg-white text-neutral-950 border border-neutral-300 shadow-2xl max-w-3xl w-[92vw] max-h-[88vh] rounded-none m-auto font-mono"
      >
        {selectedItem && (
          <div className="flex flex-col max-h-[88vh]">
            {/* Шапка модалки */}
            <div className="p-4 border-b border-neutral-200 flex items-start justify-between gap-3 shrink-0 bg-neutral-50">
              <div className="min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="px-2 py-0.5 text-[10px] font-bold uppercase bg-red-700 text-white">
                    {selectedItem.platform || 'app'} · ×{selectedItem.occurrence_count}
                  </span>
                  {(selectedItem.regression_count || 0) > 0 && (
                    <span className="px-2 py-0.5 text-[10px] font-bold uppercase bg-amber-500 text-neutral-950">
                      РЕГРЕССИЯ #{selectedItem.regression_count}
                    </span>
                  )}
                  <h1
                    id="recurring-error-dialog-title"
                    className="text-sm font-bold text-neutral-950 truncate"
                  >
                    {selectedItem.source_file}:{selectedItem.function_name}
                  </h1>
                </div>
                <div className="text-[11px] text-neutral-500 mt-1 break-all">
                  {selectedItem.error_signature}
                </div>
              </div>

              <button
                type="button"
                onClick={() => setSelectedItem(null)}
                aria-label="Закрыть окно"
                className="p-1.5 text-neutral-500 hover:text-neutral-950 hover:bg-neutral-200 transition-colors cursor-pointer shrink-0"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {/* Метаданные и ссылки */}
            <div className="px-4 py-3 border-b border-neutral-200 space-y-2 text-xs shrink-0">
              {selectedItem.human_summary && (
                <div className="p-2 bg-neutral-100 border border-neutral-200 text-neutral-950 font-semibold leading-snug">
                  {selectedItem.human_summary}
                </div>
              )}
              {(selectedItem.regression_count || 0) > 0 && (
                <div className="p-2 bg-amber-50 border border-amber-300 text-amber-950 text-[11px] leading-snug">
                  Этот сбой уже отмечался исправленным ({selectedItem.fix_attempts || 1} раз), но возник снова. Предыдущая история уже добавлена в промпт — нейросеть учтёт это и не сломает остальной код.
                </div>
              )}
              <div className="text-neutral-700 text-[11px] leading-snug">
                {selectedItem.last_error_message}
              </div>
              {selectedItem.sample_urls?.length > 0 && (
                <div className="flex flex-wrap items-center gap-2 text-[11px]">
                  <span className="text-neutral-500">URL сбоев:</span>
                  {selectedItem.sample_urls.slice(-3).map((u) => (
                    <a
                      key={u}
                      href={u}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 text-red-700 hover:underline max-w-xs truncate"
                    >
                      <span className="truncate">{u}</span>
                      <ExternalLink className="w-3 h-3 shrink-0" />
                    </a>
                  ))}
                </div>
              )}

              <div className="flex items-center justify-between gap-2 pt-0.5 text-[10px] text-neutral-500">
                <span>Промпт сформирован для работы внутри проекта (с учётом AGENTS.md и docs/ARCHITECTURE.md)</span>
                <span className="shrink-0">
                  Последний сбой: {formatShortTime(selectedItem.last_seen_at)}
                </span>
              </div>
            </div>

            {/* Текст промпта для копирования */}
            <div className="p-4 flex-1 min-h-0 overflow-y-auto scroll-light bg-neutral-950 text-neutral-100">
              <pre className="text-[11px] leading-relaxed whitespace-pre-wrap break-words font-mono">
                {activePrompt}
              </pre>
            </div>

            {/* Панель действий */}
            <div className="p-3 border-t border-neutral-200 bg-white space-y-2 shrink-0">
              <div className="space-y-1">
                <label
                  htmlFor="fix-summary-input"
                  className="block text-[10px] font-bold uppercase tracking-wider text-neutral-600"
                >
                  Краткий отчёт от нейросети (блок FIX_SUMMARY) — обязателен для закрытия
                </label>
                <textarea
                  id="fix-summary-input"
                  rows={2}
                  value={resolutionNote}
                  onChange={(e) => {
                    setResolutionNote(e.target.value)
                    if (resolveError) setResolveError(null)
                  }}
                  placeholder="Вставьте короткий текст от нейросети: что было изменено и почему..."
                  className="w-full p-2 text-[11px] bg-neutral-50 border border-neutral-300 text-neutral-950 focus:outline-none focus:border-neutral-900 rounded-none resize-none"
                />
                {resolveError && (
                  <div className="text-[10px] text-red-700 font-semibold">
                    {resolveError}
                  </div>
                )}
              </div>

              <div className="flex items-center justify-between gap-2 flex-wrap">
                <button
                  type="button"
                  onClick={() => handleResolve(selectedItem.error_signature)}
                  disabled={isResolving || resolutionNote.replace(/^FIX_SUMMARY\s*:?\s*/i, '').trim().length < 10}
                  title={
                    resolutionNote.replace(/^FIX_SUMMARY\s*:?\s*/i, '').trim().length < 10
                      ? 'Сначала вставьте FIX_SUMMARY от нейросети (минимум 10 символов)'
                      : 'Перевести инцидент на проверку отсутствия регрессий'
                  }
                  className="h-8 px-3 text-xs font-semibold text-neutral-800 hover:text-neutral-950 bg-neutral-100 hover:bg-neutral-200 border border-neutral-300 transition-colors cursor-pointer inline-flex items-center gap-1.5 disabled:opacity-45 disabled:cursor-not-allowed shrink-0"
                >
                  <CheckCircle2 className="w-3.5 h-3.5" />
                  <span>{isResolving ? 'Сохранение...' : 'Отметить исправленной'}</span>
                </button>

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => handleCopy(activePrompt, 'modal_prompt')}
                    className="px-4 py-1.5 text-xs font-bold uppercase tracking-wider text-white bg-red-700 hover:bg-red-600 transition-colors cursor-pointer inline-flex items-center gap-1.5"
                  >
                    {copiedId === 'modal_prompt' ? (
                      <>
                        <Check className="w-3.5 h-3.5" />
                        <span>Промпт скопирован</span>
                      </>
                    ) : (
                      <>
                        <Copy className="w-3.5 h-3.5" />
                        <span>Копировать промпт</span>
                      </>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => setSelectedItem(null)}
                    className="px-3 py-1.5 text-xs font-semibold text-neutral-700 hover:text-neutral-950 bg-neutral-100 hover:bg-neutral-200 transition-colors cursor-pointer"
                  >
                    Закрыть
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}
      </dialog>
    </div>
  )
}
