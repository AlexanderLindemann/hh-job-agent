import React, { useState, useEffect, useRef, useCallback } from 'react'
import { FileText, Plus, Pencil, Check, X } from 'lucide-react'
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
  vacancy_validation_prompt_ru?: string
  vacancy_validation_prompt_en?: string
  resume_short?: string
  cover_letters?: Record<string, string>
  qa_total?: number
  qa_needs_review?: number
}

interface ResumeSummaryWidgetProps {
  refreshTrigger?: number
  onOpenResumeSetup?: () => void
  onSummaryUpdated?: () => void
}

const CANDIDATE_FIELDS: Array<{ key: string; label: string; placeholder: string }> = [
  { key: 'name', label: 'Имя', placeholder: 'Александр Линдеманн' },
  { key: 'name_en', label: 'Name (EN)', placeholder: 'Aleksandr Lindemann' },
  { key: 'phone', label: 'Телефон', placeholder: '+7 950 542 18 42' },
  { key: 'email', label: 'Email', placeholder: 'name@example.com' },
  { key: 'telegram', label: 'Telegram', placeholder: '@username' },
  { key: 'city_ru', label: 'Город', placeholder: 'Москва' },
  { key: 'city_en', label: 'City', placeholder: 'Remote' },
  { key: 'location', label: 'Локация', placeholder: 'Удалённо' },
  { key: 'english_level', label: 'Английский', placeholder: 'B2 Upper-Intermediate' },
  { key: 'github', label: 'GitHub', placeholder: 'https://github.com/...' },
  { key: 'linkedin', label: 'LinkedIn', placeholder: 'https://linkedin.com/in/...' },
  { key: 'portfolio', label: 'Портфолио', placeholder: 'https://...' },
  { key: 'current_employer', label: 'Текущая компания', placeholder: 'Компания' },
  { key: 'current_title', label: 'Текущая роль', placeholder: 'Senior Backend Engineer' },
  { key: 'salary_expectation_rub', label: 'Зарплата (RUB)', placeholder: 'от 250 000 руб' },
  { key: 'salary_expectation_usd', label: 'Зарплата (USD)', placeholder: 'from 3000 USD' }
]

export const ResumeSummaryWidget: React.FC<ResumeSummaryWidgetProps> = ({
  refreshTrigger = 0,
  onOpenResumeSetup,
  onSummaryUpdated
}) => {
  const [data, setData] = useState<ResumeSummaryData | null>(null)
  const [isOpen, setIsOpen] = useState(false)
  const [editingKey, setEditingKey] = useState<string | null>(null)
  const [draftValue, setDraftValue] = useState('')
  const [isSaving, setIsSaving] = useState(false)
  const [justSaved, setJustSaved] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const savedTimerRef = useRef<number | null>(null)

  const fetchSummary = useCallback(async () => {
    try {
      const res = await apiFetch('/api/resume_summary')
      if (res.ok) {
        const json: ResumeSummaryData = await res.json()
        setData(json)
      }
    } catch {
      // ignore transient network errors
    }
  }, [])

  useEffect(() => {
    fetchSummary()
  }, [fetchSummary, refreshTrigger])

  useEffect(() => {
    return () => {
      if (savedTimerRef.current !== null) {
        window.clearTimeout(savedTimerRef.current)
      }
    }
  }, [])

  useEffect(() => {
    const dlg = dialogRef.current
    if (!dlg) return
    if (isOpen) {
      fetchSummary()
      if (!dlg.open) dlg.showModal()
    } else {
      setEditingKey(null)
      setSaveError(null)
      setJustSaved(false)
      if (dlg.open) dlg.close()
    }
  }, [isOpen, fetchSummary])

  const triggerSavedIndicator = () => {
    setJustSaved(true)
    if (savedTimerRef.current !== null) {
      window.clearTimeout(savedTimerRef.current)
    }
    savedTimerRef.current = window.setTimeout(() => {
      setJustSaved(false)
    }, 2400)
  }

  const savePartial = async (payload: Record<string, unknown>) => {
    if (isSaving) return
    setIsSaving(true)
    setSaveError(null)
    try {
      const res = await apiFetch('/api/resume_summary/update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      })
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`)
      }
      const updated: ResumeSummaryData = await res.json()
      setData(updated)
      setEditingKey(null)
      triggerSavedIndicator()
      onSummaryUpdated?.()
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : 'Не удалось сохранить')
    } finally {
      setIsSaving(false)
    }
  }

  const startEdit = (key: string, currentValue: string) => {
    setSaveError(null)
    setEditingKey(key)
    setDraftValue(currentValue)
  }

  const cancelEdit = () => {
    setEditingKey(null)
    setDraftValue('')
    setSaveError(null)
  }

  const hasRu = Boolean(data?.has_ru)
  const hasEn = Boolean(data?.has_en)
  const loadedCount = Number(hasRu) + Number(hasEn)
  const specialtyTitle =
    data?.resume_titles?.ru ||
    data?.resume_titles?.en ||
    String(data?.candidate?.title || '') ||
    'Резюме'

  const ActionIcons: React.FC<{
    isEditing: boolean
    editLabel: string
    onEdit: () => void
    onSave: () => void
  }> = ({ isEditing, editLabel, onEdit, onSave }) =>
    isEditing ? (
      <div className="flex items-center gap-0.5 shrink-0">
        <button
          type="button"
          onClick={onSave}
          disabled={isSaving}
          aria-label="Сохранить"
          className="p-1 rounded-md text-neutral-200 hover:text-white hover:bg-white/[0.1] transition-colors cursor-pointer disabled:opacity-40"
        >
          <Check className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={cancelEdit}
          disabled={isSaving}
          aria-label="Отменить"
          className="p-1 rounded-md text-neutral-500 hover:text-neutral-200 hover:bg-white/[0.08] transition-colors cursor-pointer"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>
    ) : (
      <button
        type="button"
        onClick={onEdit}
        aria-label={editLabel}
        className="p-1 rounded-md text-neutral-500 hover:text-white hover:bg-white/[0.07] transition-colors cursor-pointer shrink-0"
      >
        <Pencil className="w-3.5 h-3.5" />
      </button>
    )

  const handleInlineKeyDown = (e: React.KeyboardEvent, onSave: () => void, multiline = false) => {
    if (e.key === 'Escape') {
      e.stopPropagation()
      cancelEdit()
    } else if (e.key === 'Enter' && (!multiline || e.metaKey || e.ctrlKey)) {
      e.preventDefault()
      onSave()
    }
  }

  return (
    <>
      <button
        type="button"
        onClick={() => setIsOpen(true)}
        className="h-[30px] px-2 sm:px-2.5 flex items-center gap-1 sm:gap-1.5 text-[11px] sm:text-xs font-mono font-bold rounded-none border bg-neutral-900 hover:bg-neutral-800 text-neutral-200 border-neutral-800 hover:border-neutral-700 transition-colors cursor-pointer select-none whitespace-nowrap shrink-0"
      >
        <span>Резюме</span>
        <span className="flex items-center gap-1 pl-0.5">
          {loadedCount >= 1 ? (
            <FileText className="w-3.5 h-3.5 text-white shrink-0" />
          ) : (
            <Plus className="w-3.5 h-3.5 text-neutral-500 shrink-0" />
          )}
          {loadedCount >= 2 ? (
            <FileText className="w-3.5 h-3.5 text-neutral-300 shrink-0" />
          ) : (
            <Plus className="w-3.5 h-3.5 text-neutral-500 shrink-0" />
          )}
        </span>
      </button>

      <dialog
        ref={dialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-labelledby="resume-summary-dialog-title"
        onCancel={(e) => {
          if (editingKey !== null) {
            e.preventDefault()
            cancelEdit()
          }
        }}
        onClose={() => setIsOpen(false)}
        onClick={(e) => {
          if (e.target === dialogRef.current) {
            setIsOpen(false)
          }
        }}
        className="p-0 bg-[#0c0c0f] text-neutral-100 rounded-2xl border border-white/25 shadow-[0_24px_64px_rgba(0,0,0,0.85)] max-w-3xl w-[92vw] max-h-[86vh] m-auto font-sans outline-none overflow-hidden"
      >
        <div className="flex flex-col max-h-[calc(86vh-2px)] px-6 py-6">
          {/* Clean Header: specialty title only, zero vertical shift on edit */}
          <div className="pb-5 shrink-0">
            <div className="flex items-center justify-between gap-3 min-h-[28px]">
              {editingKey === 'resume_title' ? (
                <input
                  autoFocus
                  type="text"
                  value={draftValue}
                  onChange={(e) => setDraftValue(e.target.value)}
                  onKeyDown={(e) =>
                    handleInlineKeyDown(e, () => savePartial({ resume_title: draftValue }))
                  }
                  className="flex-1 min-w-0 h-7 px-2.5 rounded-lg bg-white/[0.08] text-base font-medium tracking-tight text-white outline-none"
                />
              ) : (
                <h1
                  id="resume-summary-dialog-title"
                  className="text-lg font-medium tracking-tight text-white leading-7 truncate"
                >
                  {specialtyTitle}
                </h1>
              )}
              {(hasRu || hasEn) && (
                <ActionIcons
                  isEditing={editingKey === 'resume_title'}
                  editLabel="Редактировать название специальности"
                  onEdit={() => startEdit('resume_title', specialtyTitle)}
                  onSave={() => savePartial({ resume_title: draftValue })}
                />
              )}
            </div>
          </div>

          {/* Scrollable Airy Body */}
          <div className="flex-1 min-h-0 overflow-y-auto scroll-dark space-y-5 pr-1">
            {saveError && (
              <div className="px-4 py-2 rounded-xl bg-red-500/10 text-xs text-red-300" role="alert">
                {saveError}
              </div>
            )}

            {!hasRu && !hasEn ? (
              <div className="p-8 rounded-2xl bg-white/[0.03] text-center">
                <p className="text-sm text-neutral-400">Резюме ещё не загружено.</p>
              </div>
            ) : (
              <>
                {/* Search Queries, Tone & Filtering */}
                <section className="p-4 rounded-2xl bg-white/[0.03] space-y-4">
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    {/* Target query pill (fixed h-8 so edit never shifts layout) */}
                    <div className="h-8 inline-flex items-center gap-1.5 px-2.5 rounded-lg bg-white/[0.08] text-white">
                      {editingKey === 'target_query' ? (
                        <input
                          autoFocus
                          type="text"
                          value={draftValue}
                          onChange={(e) => setDraftValue(e.target.value)}
                          onKeyDown={(e) =>
                            handleInlineKeyDown(e, () => savePartial({ target_query: draftValue }))
                          }
                          className="w-36 h-6 px-1.5 rounded bg-white/[0.1] text-xs text-white outline-none"
                        />
                      ) : (
                        <span>{data?.target_query || 'Основной запрос'}</span>
                      )}
                      <ActionIcons
                        isEditing={editingKey === 'target_query'}
                        editLabel="Редактировать основной запрос"
                        onEdit={() => startEdit('target_query', data?.target_query || '')}
                        onSave={() => savePartial({ target_query: draftValue })}
                      />
                    </div>

                    {/* City pill (fixed h-8) */}
                    <div className="h-8 inline-flex items-center gap-1.5 px-2.5 rounded-lg bg-white/[0.04] text-neutral-300">
                      {editingKey === 'city' ? (
                        <input
                          autoFocus
                          type="text"
                          value={draftValue}
                          onChange={(e) => setDraftValue(e.target.value)}
                          onKeyDown={(e) =>
                            handleInlineKeyDown(e, () => savePartial({ city: draftValue }))
                          }
                          className="w-28 h-6 px-1.5 rounded bg-white/[0.1] text-xs text-white outline-none"
                        />
                      ) : (
                        <span>{data?.city || 'Город'}</span>
                      )}
                      <ActionIcons
                        isEditing={editingKey === 'city'}
                        editLabel="Редактировать город"
                        onEdit={() => startEdit('city', data?.city || '')}
                        onSave={() => savePartial({ city: draftValue })}
                      />
                    </div>

                    {/* Remote format toggle (fixed h-8) */}
                    <button
                      type="button"
                      disabled={isSaving}
                      onClick={() => savePartial({ only_remote: !data?.only_remote })}
                      className="h-8 px-3 rounded-lg bg-white/[0.04] hover:bg-white/[0.08] text-neutral-300 hover:text-white transition-colors cursor-pointer"
                    >
                      {data?.only_remote ? 'Только удалённо' : 'Любой формат'}
                    </button>

                    {/* Min fit score pill (fixed h-8) */}
                    <div className="h-8 inline-flex items-center gap-1.5 px-2.5 rounded-lg bg-white/[0.04] text-neutral-300">
                      {editingKey === 'min_fit_score' ? (
                        <input
                          autoFocus
                          type="text"
                          inputMode="numeric"
                          value={draftValue}
                          onChange={(e) => setDraftValue(e.target.value)}
                          onKeyDown={(e) =>
                            handleInlineKeyDown(e, () =>
                              savePartial({ min_fit_score: Number(draftValue) || 7 })
                            )
                          }
                          className="w-10 h-6 px-1.5 rounded bg-white/[0.1] text-xs text-white outline-none text-center"
                        />
                      ) : (
                        <span>Мин. оценка: {data?.min_fit_score ?? 7}/10</span>
                      )}
                      <ActionIcons
                        isEditing={editingKey === 'min_fit_score'}
                        editLabel="Редактировать минимальную оценку"
                        onEdit={() =>
                          startEdit('min_fit_score', String(data?.min_fit_score ?? 7))
                        }
                        onSave={() => savePartial({ min_fit_score: Number(draftValue) || 7 })}
                      />
                    </div>
                  </div>

                  {/* RU Keywords */}
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2 min-h-[24px]">
                      <span className="text-xs text-neutral-400">Ключевые слова (RU)</span>
                      <ActionIcons
                        isEditing={editingKey === 'search_queries'}
                        editLabel="Редактировать ключевые слова RU"
                        onEdit={() =>
                          startEdit('search_queries', (data?.search_queries || []).join(', '))
                        }
                        onSave={() =>
                          savePartial({
                            search_queries: draftValue
                              .split(',')
                              .map((s) => s.trim())
                              .filter(Boolean)
                          })
                        }
                      />
                    </div>
                    {editingKey === 'search_queries' ? (
                      <input
                        autoFocus
                        type="text"
                        value={draftValue}
                        onChange={(e) => setDraftValue(e.target.value)}
                        onKeyDown={(e) =>
                          handleInlineKeyDown(e, () =>
                            savePartial({
                              search_queries: draftValue
                                .split(',')
                                .map((s) => s.trim())
                                .filter(Boolean)
                            })
                          )
                        }
                        placeholder="Java, Kotlin, LLM Engineer"
                        className="w-full h-8 px-3 rounded-lg bg-white/[0.07] text-xs text-white outline-none"
                      />
                    ) : (
                      <div className="flex flex-wrap gap-1.5 min-h-[32px] items-center">
                        {(data?.search_queries || []).length > 0 ? (
                          data?.search_queries?.map((q) => (
                            <span
                              key={q}
                              className="px-2.5 py-1 rounded-lg bg-white/[0.05] text-xs text-neutral-200"
                            >
                              {q}
                            </span>
                          ))
                        ) : (
                          <span className="text-xs text-neutral-500">Не заданы</span>
                        )}
                      </div>
                    )}
                  </div>

                  {/* EN Keywords */}
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2 min-h-[24px]">
                      <span className="text-xs text-neutral-400">Ключевые слова (EN)</span>
                      <ActionIcons
                        isEditing={editingKey === 'linkedin_queries'}
                        editLabel="Редактировать ключевые слова EN"
                        onEdit={() =>
                          startEdit('linkedin_queries', (data?.linkedin_queries || []).join(', '))
                        }
                        onSave={() =>
                          savePartial({
                            linkedin_queries: draftValue
                              .split(',')
                              .map((s) => s.trim())
                              .filter(Boolean)
                          })
                        }
                      />
                    </div>
                    {editingKey === 'linkedin_queries' ? (
                      <input
                        autoFocus
                        type="text"
                        value={draftValue}
                        onChange={(e) => setDraftValue(e.target.value)}
                        onKeyDown={(e) =>
                          handleInlineKeyDown(e, () =>
                            savePartial({
                              linkedin_queries: draftValue
                                .split(',')
                                .map((s) => s.trim())
                                .filter(Boolean)
                            })
                          )
                        }
                        placeholder="Java Developer, Kotlin Developer, AI Backend"
                        className="w-full h-8 px-3 rounded-lg bg-white/[0.07] text-xs text-white outline-none"
                      />
                    ) : (
                      <div className="flex flex-wrap gap-1.5 min-h-[32px] items-center">
                        {(data?.linkedin_queries || []).length > 0 ? (
                          data?.linkedin_queries?.map((q) => (
                            <span
                              key={q}
                              className="px-2.5 py-1 rounded-lg bg-white/[0.05] text-xs text-neutral-200"
                            >
                              {q}
                            </span>
                          ))
                        ) : (
                          <span className="text-xs text-neutral-500">Не заданы</span>
                        )}
                      </div>
                    )}
                  </div>

                  {/* Cover Letter Tone */}
                  <div className="space-y-2 pt-1">
                    <div className="flex items-center justify-between gap-2 min-h-[24px]">
                      <span className="text-xs text-neutral-400">Тон и акценты писем</span>
                      <ActionIcons
                        isEditing={editingKey === 'cover_letter_tone'}
                        editLabel="Редактировать тон и акценты писем"
                        onEdit={() =>
                          startEdit('cover_letter_tone', data?.cover_letter_tone || '')
                        }
                        onSave={() => savePartial({ cover_letter_tone: draftValue })}
                      />
                    </div>
                    {editingKey === 'cover_letter_tone' ? (
                      <textarea
                        autoFocus
                        value={draftValue}
                        onChange={(e) => setDraftValue(e.target.value)}
                        onKeyDown={(e) =>
                          handleInlineKeyDown(
                            e,
                            () => savePartial({ cover_letter_tone: draftValue }),
                            true
                          )
                        }
                        placeholder="Уверенный, лаконичный тон..."
                        className="w-full h-[64px] px-3 py-2 rounded-xl bg-white/[0.07] text-xs text-white leading-relaxed outline-none resize-none scroll-dark"
                      />
                    ) : (
                      <p className="text-xs text-neutral-200 leading-relaxed min-h-[40px]">
                        {data?.cover_letter_tone || 'Не задано — используется стиль по умолчанию'}
                      </p>
                    )}
                  </div>
                </section>

                {/* General Candidate Data (synced with Q&A, fixed cell height — zero shift) */}
                <section className="p-4 rounded-2xl bg-white/[0.03] space-y-3">
                  <div className="text-xs text-neutral-400">Общие данные соискателя</div>
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                    {CANDIDATE_FIELDS.map(({ key, label, placeholder }) => {
                      const rawVal = data?.candidate?.[key]
                      const strVal = rawVal !== undefined && rawVal !== null ? String(rawVal) : ''
                      const editId = `cand_${key}`
                      const isEditing = editingKey === editId

                      return (
                        <div
                          key={key}
                          className="group px-3 py-2 rounded-xl bg-white/[0.03] hover:bg-white/[0.05] transition-colors h-[58px] flex flex-col justify-center"
                        >
                          <div className="text-[11px] text-neutral-500 leading-tight mb-1">
                            {label}
                          </div>
                          <div className="flex items-center justify-between gap-1.5 h-6">
                            {isEditing ? (
                              <input
                                autoFocus
                                type="text"
                                value={draftValue}
                                onChange={(e) => setDraftValue(e.target.value)}
                                onKeyDown={(e) =>
                                  handleInlineKeyDown(e, () =>
                                    savePartial({ candidate: { [key]: draftValue } })
                                  )
                                }
                                placeholder={placeholder}
                                className="flex-1 min-w-0 h-6 px-2 rounded bg-white/[0.09] text-xs text-white outline-none"
                              />
                            ) : (
                              <div
                                className={`text-xs truncate flex-1 min-w-0 ${
                                  strVal ? 'text-neutral-100' : 'text-neutral-600'
                                }`}
                                title={strVal || undefined}
                              >
                                {strVal || '—'}
                              </div>
                            )}
                            <div
                              className={
                                isEditing
                                  ? 'opacity-100'
                                  : 'opacity-50 group-hover:opacity-100 transition-opacity'
                              }
                            >
                              <ActionIcons
                                isEditing={isEditing}
                                editLabel={`Редактировать: ${label}`}
                                onEdit={() => startEdit(editId, strVal)}
                                onSave={() => savePartial({ candidate: { [key]: draftValue } })}
                              />
                            </div>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                </section>

                {/* Cover Letter Templates (RU / EN) */}
                <section className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  {(['ru', 'en'] as const).map((langKey) => {
                    const tpl = data?.cover_letters?.[langKey] || ''
                    const editId = `cover_${langKey}`
                    const isEditing = editingKey === editId
                    return (
                      <div key={langKey} className="p-4 rounded-2xl bg-white/[0.03] space-y-2">
                        <div className="flex items-center justify-between gap-2 min-h-[24px]">
                          <span className="text-xs text-neutral-400">
                            Шаблон письма ({langKey.toUpperCase()})
                          </span>
                          <ActionIcons
                            isEditing={isEditing}
                            editLabel={`Редактировать шаблон письма ${langKey.toUpperCase()}`}
                            onEdit={() => startEdit(editId, tpl)}
                            onSave={() => savePartial({ cover_letters: { [langKey]: draftValue } })}
                          />
                        </div>
                        {isEditing ? (
                          <textarea
                            autoFocus
                            value={draftValue}
                            onChange={(e) => setDraftValue(e.target.value)}
                            onKeyDown={(e) =>
                              handleInlineKeyDown(
                                e,
                                () => savePartial({ cover_letters: { [langKey]: draftValue } }),
                                true
                              )
                            }
                            className="w-full h-28 px-3 py-2 rounded-xl bg-white/[0.07] text-xs text-white leading-relaxed outline-none resize-none scroll-dark"
                          />
                        ) : (
                          <div className="h-28 text-xs text-neutral-200 whitespace-pre-wrap leading-relaxed overflow-y-auto scroll-dark">
                            {tpl || 'Не задан'}
                          </div>
                        )}
                      </div>
                    )
                  })}
                </section>

                {/* Structured LLM Profile Digests */}
                {(data?.resume_structured_ru || data?.resume_short) && (
                  <section className="p-4 rounded-2xl bg-white/[0.03] space-y-2">
                    <div className="flex items-center justify-between gap-2 min-h-[24px]">
                      <span className="text-xs text-neutral-400">
                        Выжимка резюме для оценки вакансий (RU)
                      </span>
                      <ActionIcons
                        isEditing={editingKey === 'resume_structured_ru'}
                        editLabel="Редактировать выжимку резюме RU"
                        onEdit={() =>
                          startEdit(
                            'resume_structured_ru',
                            data?.resume_structured_ru || data?.resume_short || ''
                          )
                        }
                        onSave={() => savePartial({ resume_structured_ru: draftValue })}
                      />
                    </div>
                    {editingKey === 'resume_structured_ru' ? (
                      <textarea
                        autoFocus
                        value={draftValue}
                        onChange={(e) => setDraftValue(e.target.value)}
                        onKeyDown={(e) =>
                          handleInlineKeyDown(
                            e,
                            () => savePartial({ resume_structured_ru: draftValue }),
                            true
                          )
                        }
                        className="w-full h-36 px-3 py-2 rounded-xl bg-white/[0.07] text-xs text-white leading-relaxed outline-none resize-none scroll-dark"
                      />
                    ) : (
                      <div className="h-36 text-xs text-neutral-300 leading-relaxed whitespace-pre-wrap overflow-y-auto scroll-dark">
                        {data?.resume_structured_ru || data?.resume_short}
                      </div>
                    )}
                  </section>
                )}

                {data?.resume_structured_en && (
                  <section className="p-4 rounded-2xl bg-white/[0.03] space-y-2">
                    <div className="flex items-center justify-between gap-2 min-h-[24px]">
                      <span className="text-xs text-neutral-400">
                        Выжимка резюме для оценки вакансий (EN)
                      </span>
                      <ActionIcons
                        isEditing={editingKey === 'resume_structured_en'}
                        editLabel="Редактировать выжимку резюме EN"
                        onEdit={() =>
                          startEdit('resume_structured_en', data?.resume_structured_en || '')
                        }
                        onSave={() => savePartial({ resume_structured_en: draftValue })}
                      />
                    </div>
                    {editingKey === 'resume_structured_en' ? (
                      <textarea
                        autoFocus
                        value={draftValue}
                        onChange={(e) => setDraftValue(e.target.value)}
                        onKeyDown={(e) =>
                          handleInlineKeyDown(
                            e,
                            () => savePartial({ resume_structured_en: draftValue }),
                            true
                          )
                        }
                        className="w-full h-36 px-3 py-2 rounded-xl bg-white/[0.07] text-xs text-white leading-relaxed outline-none resize-none scroll-dark"
                      />
                    ) : (
                      <div className="h-36 text-xs text-neutral-300 leading-relaxed whitespace-pre-wrap overflow-y-auto scroll-dark">
                        {data?.resume_structured_en}
                      </div>
                    )}
                  </section>
                )}

                {/* Generated Vacancy Validation Prompts (RU domestic / EN international) */}
                {(
                  [
                    {
                      key: 'vacancy_validation_prompt_ru' as const,
                      visible: hasRu || Boolean(data?.vacancy_validation_prompt_ru),
                      title: 'Промпт валидации вакансий — РФ компании (RU)',
                      hint: 'Для российских компаний внутри РФ (без проверки офис/удалёнка и заграничных виз)',
                      editLabel: 'Редактировать промпт валидации РФ',
                      value: data?.vacancy_validation_prompt_ru || ''
                    },
                    {
                      key: 'vacancy_validation_prompt_en' as const,
                      visible: hasEn || Boolean(data?.vacancy_validation_prompt_en),
                      title: 'Промпт валидации вакансий — зарубежные и релокация (EN)',
                      hint: 'Для иностранных компаний и русскоязычных команд вне РФ (виза, релокация, B2B, язык)',
                      editLabel: 'Редактировать промпт валидации зарубежных вакансий',
                      value: data?.vacancy_validation_prompt_en || ''
                    }
                  ] as const
                )
                  .filter((item) => item.visible)
                  .map((item) => {
                    const isEditing = editingKey === item.key
                    return (
                      <section key={item.key} className="p-4 rounded-2xl bg-white/[0.03] space-y-2">
                        <div className="flex items-start justify-between gap-2 min-h-[24px]">
                          <div className="space-y-0.5 min-w-0">
                            <div className="text-xs text-neutral-300">{item.title}</div>
                            <div className="text-[11px] text-neutral-500">{item.hint}</div>
                          </div>
                          <ActionIcons
                            isEditing={isEditing}
                            editLabel={item.editLabel}
                            onEdit={() => startEdit(item.key, item.value)}
                            onSave={() => savePartial({ [item.key]: draftValue })}
                          />
                        </div>
                        {isEditing ? (
                          <textarea
                            autoFocus
                            value={draftValue}
                            onChange={(e) => setDraftValue(e.target.value)}
                            onKeyDown={(e) =>
                              handleInlineKeyDown(
                                e,
                                () => savePartial({ [item.key]: draftValue }),
                                true
                              )
                            }
                            className="w-full h-44 px-3 py-2 rounded-xl bg-white/[0.07] text-xs text-white leading-relaxed outline-none resize-none scroll-dark"
                          />
                        ) : (
                          <div className="h-44 text-xs text-neutral-300 leading-relaxed whitespace-pre-wrap overflow-y-auto scroll-dark">
                            {item.value || 'Промпт ещё не сформирован'}
                          </div>
                        )}
                      </section>
                    )
                  })}
              </>
            )}
          </div>

          {/* Clean Footer: subtle 'Сохранено' left of Update Resume, no Q&A counter */}
          <div className="pt-5 flex items-center justify-end gap-3 shrink-0">
            <span
              aria-live="polite"
              className={`text-xs text-neutral-400 transition-opacity duration-300 select-none ${
                justSaved ? 'opacity-100' : 'opacity-0 pointer-events-none'
              }`}
            >
              Сохранено
            </span>
            {onOpenResumeSetup && (
              <button
                type="button"
                onClick={() => {
                  setIsOpen(false)
                  onOpenResumeSetup()
                }}
                className="h-10 px-4 rounded-xl border border-white/15 bg-white/[0.04] hover:bg-white/[0.09] text-xs font-medium text-neutral-100 transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
              >
                Обновить резюме
              </button>
            )}
            <button
              type="button"
              onClick={() => setIsOpen(false)}
              className="h-10 px-5 rounded-xl bg-white hover:bg-neutral-200 text-neutral-950 text-xs font-medium transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/40"
            >
              Закрыть
            </button>
          </div>
        </div>
      </dialog>
    </>
  )
}
