import React, { useState, useEffect, useRef, useCallback } from 'react'
import { FileText, Plus, X, RefreshCw, Sparkles } from 'lucide-react'
import { apiFetch } from '@/lib/api'

export interface ResumeSummaryData {
  has_ru: boolean
  has_en: boolean
  ru_file?: string
  en_file?: string
  resume_titles?: { ru?: string; en?: string }
  target_query?: string
  search_queries?: string[]
  linkedin_queries?: string[]
  city?: string
  only_remote?: boolean
  min_salary?: number | null
  min_fit_score?: number
  cover_letter_tone?: string
  candidate?: Record<string, string | number | boolean>
  resume_structured_ru?: string
  resume_structured_en?: string
  resume_short?: string
  cover_letters?: Record<string, string>
  qa_total?: number
  qa_needs_review?: number
}

interface ResumeSummaryWidgetProps {
  refreshTrigger?: number
  onOpenResumeSetup?: () => void
}

const CANDIDATE_LABELS: Record<string, string> = {
  name: 'Имя',
  name_en: 'Name (EN)',
  title: 'Должность',
  email: 'Email',
  phone: 'Телефон',
  telegram: 'Telegram',
  city_ru: 'Город',
  city_en: 'City',
  location: 'Локация',
  english_level: 'Английский',
  github: 'GitHub',
  linkedin: 'LinkedIn',
  portfolio: 'Портфолио',
  current_employer: 'Текущая компания',
  current_title: 'Текущая роль',
  salary_expectation_rub: 'Зарплата (RUB)',
  salary_expectation_usd: 'Зарплата (USD)'
}

export const ResumeSummaryWidget: React.FC<ResumeSummaryWidgetProps> = ({
  refreshTrigger = 0,
  onOpenResumeSetup
}) => {
  const [data, setData] = useState<ResumeSummaryData | null>(null)
  const [isOpen, setIsOpen] = useState(false)
  const [isLoading, setIsLoading] = useState(false)
  const dialogRef = useRef<HTMLDialogElement>(null)

  const fetchSummary = useCallback(async () => {
    setIsLoading(true)
    try {
      const res = await apiFetch('/api/resume_summary')
      if (res.ok) {
        const json: ResumeSummaryData = await res.json()
        setData(json)
      }
    } catch {
      // ignore transient network errors
    } finally {
      setIsLoading(false)
    }
  }, [])

  useEffect(() => {
    fetchSummary()
  }, [fetchSummary, refreshTrigger])

  useEffect(() => {
    const dlg = dialogRef.current
    if (!dlg) return
    if (isOpen) {
      fetchSummary()
      if (!dlg.open) dlg.showModal()
    } else if (dlg.open) {
      dlg.close()
    }
  }, [isOpen, fetchSummary])

  // Light-dismiss fallback for WebKit/Safari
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
      if (!inside) dlg.close()
    }
    dlg.addEventListener('click', handleBackdropClick)
    return () => dlg.removeEventListener('click', handleBackdropClick)
  }, [])

  const hasRu = Boolean(data?.has_ru)
  const hasEn = Boolean(data?.has_en)
  const loadedCount = Number(hasRu) + Number(hasEn)

  const candidateEntries = Object.entries(data?.candidate || {}).filter(([k, v]) => {
    if (v === undefined || v === null || v === '') return false
    return Boolean(CANDIDATE_LABELS[k])
  })

  return (
    <>
      <button
        type="button"
        onClick={() => setIsOpen(true)}
        title={
          loadedCount === 2
            ? 'Загружены оба резюме (RU и EN) — нажмите для просмотра профиля и ключей'
            : loadedCount === 1
              ? 'Загружено 1 резюме — нажмите для просмотра или добавления второго'
              : 'Резюме не загружено — нажмите для настройки'
        }
        className="h-[30px] px-2.5 flex items-center gap-1.5 text-xs font-mono font-bold rounded-none border bg-neutral-900 hover:bg-neutral-800 text-neutral-200 border-neutral-800 hover:border-neutral-700 transition-colors cursor-pointer select-none whitespace-nowrap shrink-0"
      >
        <span>Резюме</span>
        <span className="flex items-center gap-1 pl-0.5">
          {loadedCount >= 1 ? (
            <FileText className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
          ) : (
            <Plus className="w-3.5 h-3.5 text-neutral-500 shrink-0" />
          )}
          {loadedCount >= 2 ? (
            <FileText className="w-3.5 h-3.5 text-sky-400 shrink-0" />
          ) : (
            <Plus className="w-3.5 h-3.5 text-neutral-400 shrink-0" />
          )}
        </span>
      </button>

      <dialog
        ref={dialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-labelledby="resume-summary-dialog-title"
        onClose={() => setIsOpen(false)}
        className="p-0 bg-white text-neutral-950 border border-neutral-300 shadow-2xl max-w-3xl w-[92vw] max-h-[88vh] rounded-none m-auto font-mono"
      >
        <div className="flex flex-col max-h-[88vh]">
          {/* Header */}
          <div className="p-4 border-b border-neutral-200 flex items-start justify-between gap-3 shrink-0 bg-neutral-50">
            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="px-2 py-0.5 text-[10px] font-bold uppercase bg-neutral-900 text-white">
                  Профиль резюме
                </span>
                <span
                  className={`px-2 py-0.5 text-[10px] font-bold uppercase ${
                    hasRu ? 'bg-emerald-100 text-emerald-800' : 'bg-neutral-200 text-neutral-500'
                  }`}
                >
                  RU {hasRu ? (data?.ru_file ? `· ${data.ru_file}` : '· OK') : '· Нет'}
                </span>
                <span
                  className={`px-2 py-0.5 text-[10px] font-bold uppercase ${
                    hasEn ? 'bg-sky-100 text-sky-800' : 'bg-neutral-200 text-neutral-500'
                  }`}
                >
                  EN {hasEn ? (data?.en_file ? `· ${data.en_file}` : '· OK') : '· Нет'}
                </span>
              </div>
              <h1
                id="resume-summary-dialog-title"
                className="text-sm font-bold text-neutral-950 mt-1.5 truncate"
              >
                {data?.resume_titles?.ru || data?.resume_titles?.en || String(data?.candidate?.title || 'Сводка данных из резюме')}
              </h1>
            </div>

            <div className="flex items-center gap-1 shrink-0">
              <button
                type="button"
                onClick={fetchSummary}
                disabled={isLoading}
                title="Обновить"
                className="p-1.5 text-neutral-500 hover:text-neutral-950 hover:bg-neutral-200 transition-colors cursor-pointer disabled:opacity-40"
              >
                <RefreshCw className={`w-4 h-4 ${isLoading ? 'animate-spin' : ''}`} />
              </button>
              <button
                type="button"
                onClick={() => setIsOpen(false)}
                aria-label="Закрыть окно"
                className="p-1.5 text-neutral-500 hover:text-neutral-950 hover:bg-neutral-200 transition-colors cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
          </div>

          {/* Content */}
          <div className="p-4 flex-1 min-h-0 overflow-y-auto scroll-light space-y-4 text-xs">
            {!hasRu && !hasEn ? (
              <div className="p-6 bg-neutral-50 border border-neutral-200 text-center space-y-3">
                <div className="text-neutral-600">
                  Резюме ещё не загружено. Запустите мастер настройки, чтобы извлечь профиль, ключевые запросы и Q&A.
                </div>
                {onOpenResumeSetup && (
                  <button
                    type="button"
                    onClick={() => {
                      setIsOpen(false)
                      onOpenResumeSetup()
                    }}
                    className="h-8 px-4 bg-neutral-900 hover:bg-neutral-800 text-white text-xs font-bold uppercase tracking-wider inline-flex items-center gap-1.5 cursor-pointer"
                  >
                    <Sparkles className="w-3.5 h-3.5" />
                    <span>Загрузить резюме</span>
                  </button>
                )}
              </div>
            ) : (
              <>
                {/* Ключевые слова поиска и критерии скоринга */}
                <div className="p-3 bg-neutral-50 border border-neutral-200 space-y-2">
                  <div className="text-[11px] font-bold uppercase tracking-wider text-neutral-600">
                    Ключи поиска и параметры отбора вакансий
                  </div>
                  <div className="flex flex-wrap gap-1.5 text-[11px]">
                    {data?.target_query && (
                      <span className="px-2 py-0.5 bg-neutral-900 text-white font-bold">
                        Основной: {data.target_query}
                      </span>
                    )}
                    <span className="px-2 py-0.5 bg-neutral-200 text-neutral-800">
                      Мин. скор: {data?.min_fit_score ?? 7}/10
                    </span>
                    {data?.city && (
                      <span className="px-2 py-0.5 bg-neutral-200 text-neutral-800">
                        Город: {data.city}
                      </span>
                    )}
                    <span className="px-2 py-0.5 bg-neutral-200 text-neutral-800">
                      Формат: {data?.only_remote ? 'Только удалёнка' : 'Любой'}
                    </span>
                  </div>

                  {data?.search_queries && data.search_queries.length > 0 && (
                    <div className="space-y-1">
                      <div className="text-[10px] text-neutral-500 uppercase">Запросы (RU / площадки):</div>
                      <div className="flex flex-wrap gap-1">
                        {data.search_queries.map((q) => (
                          <span key={q} className="px-2 py-0.5 bg-white border border-neutral-300 text-neutral-900 text-[11px]">
                            {q}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {data?.linkedin_queries && data.linkedin_queries.length > 0 && (
                    <div className="space-y-1">
                      <div className="text-[10px] text-neutral-500 uppercase">Запросы (EN / LinkedIn):</div>
                      <div className="flex flex-wrap gap-1">
                        {data.linkedin_queries.map((q) => (
                          <span key={q} className="px-2 py-0.5 bg-white border border-neutral-300 text-neutral-900 text-[11px]">
                            {q}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {data?.cover_letter_tone && (
                    <div className="text-[11px] text-neutral-700 pt-1">
                      <span className="text-neutral-500">Тон и акценты писем: </span>
                      {data.cover_letter_tone}
                    </div>
                  )}
                </div>

                {/* Ключевые данные кандидата */}
                {candidateEntries.length > 0 && (
                  <div className="p-3 bg-neutral-50 border border-neutral-200 space-y-2">
                    <div className="text-[11px] font-bold uppercase tracking-wider text-neutral-600">
                      Извлечённые данные соискателя
                    </div>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 text-[11px]">
                      {candidateEntries.map(([k, v]) => (
                        <div key={k} className="flex items-baseline justify-between gap-2 border-b border-neutral-200/70 py-0.5">
                          <span className="text-neutral-500 shrink-0">{CANDIDATE_LABELS[k]}:</span>
                          <span className="text-neutral-950 font-semibold truncate text-right" title={String(v)}>
                            {String(v)}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {/* Выжимки резюме для LLM-валидации соответствия */}
                {(data?.resume_structured_ru || data?.resume_short) && (
                  <div className="space-y-1">
                    <div className="text-[11px] font-bold uppercase tracking-wider text-neutral-600">
                      Профиль для LLM-оценки вакансий (RU)
                    </div>
                    <div className="p-3 bg-neutral-950 text-neutral-100 text-[11px] leading-relaxed whitespace-pre-wrap max-h-48 overflow-y-auto scroll-dark">
                      {data.resume_structured_ru || data.resume_short}
                    </div>
                  </div>
                )}

                {data?.resume_structured_en && (
                  <div className="space-y-1">
                    <div className="text-[11px] font-bold uppercase tracking-wider text-neutral-600">
                      Профиль для LLM-оценки вакансий (EN)
                    </div>
                    <div className="p-3 bg-neutral-950 text-neutral-100 text-[11px] leading-relaxed whitespace-pre-wrap max-h-48 overflow-y-auto scroll-dark">
                      {data.resume_structured_en}
                    </div>
                  </div>
                )}

                {/* Шаблоны сопроводительных писем */}
                {(data?.cover_letters?.ru || data?.cover_letters?.en) && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    {data?.cover_letters?.ru && (
                      <div className="p-2.5 bg-neutral-50 border border-neutral-200 space-y-1">
                        <div className="text-[10px] font-bold uppercase text-neutral-500">Шаблон письма (RU)</div>
                        <div className="text-[11px] text-neutral-800 whitespace-pre-wrap leading-snug max-h-32 overflow-y-auto">
                          {data.cover_letters.ru}
                        </div>
                      </div>
                    )}
                    {data?.cover_letters?.en && (
                      <div className="p-2.5 bg-neutral-50 border border-neutral-200 space-y-1">
                        <div className="text-[10px] font-bold uppercase text-neutral-500">Шаблон письма (EN)</div>
                        <div className="text-[11px] text-neutral-800 whitespace-pre-wrap leading-snug max-h-32 overflow-y-auto">
                          {data.cover_letters.en}
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </>
            )}
          </div>

          {/* Footer */}
          <div className="p-3 border-t border-neutral-200 bg-white flex items-center justify-between gap-2 shrink-0">
            <span className="text-[11px] text-neutral-500">
              База Q&A: {data?.qa_total ?? 0} записей
              {(data?.qa_needs_review ?? 0) > 0 ? ` (требуют ответа: ${data?.qa_needs_review})` : ''}
            </span>
            <div className="flex items-center gap-2">
              {onOpenResumeSetup && (
                <button
                  type="button"
                  onClick={() => {
                    setIsOpen(false)
                    onOpenResumeSetup()
                  }}
                  className="px-3 py-1.5 text-xs font-semibold text-neutral-800 bg-neutral-100 hover:bg-neutral-200 border border-neutral-300 transition-colors cursor-pointer"
                >
                  {loadedCount < 2 ? '+ Добавить / обновить резюме' : 'Обновить резюме'}
                </button>
              )}
              <button
                type="button"
                onClick={() => setIsOpen(false)}
                className="px-3 py-1.5 text-xs font-bold text-white bg-neutral-900 hover:bg-neutral-800 transition-colors cursor-pointer"
              >
                Закрыть
              </button>
            </div>
          </div>
        </div>
      </dialog>
    </>
  )
}
