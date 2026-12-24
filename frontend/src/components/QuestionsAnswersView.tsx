import React, { useState, useEffect, useMemo } from 'react'
import { apiFetch } from '@/lib/api'

export interface QaItem {
  keywords: string[]
  answer: string
  auto_learned?: boolean
  needs_review?: boolean
  source_questions?: string[]
}

interface QuestionsAnswersViewProps {
  initialItems?: QaItem[]
  onUpdateItems?: (items: QaItem[]) => void
}

export const QuestionsAnswersView: React.FC<QuestionsAnswersViewProps> = ({
  initialItems,
  onUpdateItems
}) => {
  const [items, setItems] = useState<QaItem[]>(() => initialItems || [])
  const [editedAnswers, setEditedAnswers] = useState<Record<number, string>>({})
  const [saveStatuses, setSaveStatuses] = useState<Record<number, 'saving' | 'saved' | 'error'>>({})
  const [searchQuery, setSearchQuery] = useState('')
  const [filterMode, setFilterMode] = useState<'all' | 'auto' | 'review'>('all')
  const [isLoading, setIsLoading] = useState(!initialItems || initialItems.length === 0)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)

  const [isAdding, setIsAdding] = useState(false)
  const [newQuestion, setNewQuestion] = useState('')
  const [newAnswer, setNewAnswer] = useState('')
  const [isSubmittingNew, setIsSubmittingNew] = useState(false)
  const [isDeduplicating, setIsDeduplicating] = useState(false)
  const [dedupNotice, setDedupNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null)

  useEffect(() => {
    if (initialItems && initialItems.length > 0) {
      setItems(initialItems)
      setIsLoading(false)
    }
  }, [initialItems])

  const loadQa = async () => {
    try {
      setIsLoading(true)
      setErrorMessage(null)
      const res = await apiFetch('/api/qa')
      const ct = res.headers.get('content-type') || ''
      if (!res.ok || !ct.includes('application/json')) {
        throw new Error(`Сервер вернул статус ${res.status}. Убедитесь, что сервер перезапущен.`)
      }
      const data = await res.json()
      if (data && Array.isArray(data.answers)) {
        setItems(data.answers)
        if (onUpdateItems) onUpdateItems(data.answers)
      } else {
        throw new Error('Некорректный формат ответа Q&A')
      }
      setEditedAnswers({})
    } catch (e: any) {
      console.error('Ошибка загрузки Q&A:', e)
      if (items.length === 0) {
        setErrorMessage(e?.message || 'Не удалось загрузить базу вопросов и ответов.')
      }
    } finally {
      setIsLoading(false)
    }
  }

  useEffect(() => {
    loadQa()
  }, [])

  const handleTextChange = (idx: number, val: string) => {
    setEditedAnswers((prev) => ({ ...prev, [idx]: val }))
  }

  const handleSave = async (idx: number) => {
    const item = items[idx]
    const currentText = editedAnswers[idx] ?? item.answer
    setSaveStatuses((prev) => ({ ...prev, [idx]: 'saving' }))

    try {
      const res = await apiFetch('/api/qa/update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: idx,
          keywords: item.keywords,
          answer: currentText,
          auto_learned: false,
          needs_review: false,
          source_questions: item.source_questions || []
        })
      })

      if (res.ok) {
        const data = await res.json()
        if (data.answers) {
          setItems(data.answers)
        }
        setEditedAnswers((prev) => {
          const next = { ...prev }
          delete next[idx]
          return next
        })
        setSaveStatuses((prev) => ({ ...prev, [idx]: 'saved' }))
        setTimeout(() => {
          setSaveStatuses((prev) => {
            const next = { ...prev }
            delete next[idx]
            return next
          })
        }, 2000)
      } else {
        setSaveStatuses((prev) => ({ ...prev, [idx]: 'error' }))
      }
    } catch (e) {
      console.error('Ошибка сохранения Q&A:', e)
      setSaveStatuses((prev) => ({ ...prev, [idx]: 'error' }))
    }
  }

  const handleCancel = (idx: number) => {
    setEditedAnswers((prev) => {
      const next = { ...prev }
      delete next[idx]
      return next
    })
  }

  const handleDelete = async (idx: number) => {
    if (!confirm('Удалить этот вопрос и ответ из базы?')) return
    try {
      const res = await apiFetch('/api/qa/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ index: idx })
      })
      if (res.ok) {
        const data = await res.json()
        if (data.answers) {
          setItems(data.answers)
        }
      }
    } catch (e) {
      console.error('Ошибка удаления:', e)
    }
  }

  const handleDeduplicate = async () => {
    if (isDeduplicating || items.length < 2) return
    setIsDeduplicating(true)
    setDedupNotice(null)
    try {
      const res = await apiFetch('/api/qa/deduplicate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      })
      const ct = res.headers.get('content-type') || ''
      if (!res.ok || !ct.includes('application/json')) {
        throw new Error(`Ошибка сервера (${res.status})`)
      }
      const data = await res.json()
      if (data.status === 'ok') {
        if (Array.isArray(data.answers)) {
          setItems(data.answers)
          if (onUpdateItems) onUpdateItems(data.answers)
          setEditedAnswers({})
        }
        const removed = Number(data.removed_count || 0)
        if (removed > 0) {
          setDedupNotice({
            kind: 'ok',
            text: `Объединено дублей: ${removed} (осталось ${data.after_count} из ${data.before_count})`,
          })
        } else {
          setDedupNotice({
            kind: 'ok',
            text: 'Дублей не найдено',
          })
        }
      } else {
        setDedupNotice({
          kind: 'error',
          text: data.message || 'Не удалось объединить дубли',
        })
      }
    } catch (e: any) {
      setDedupNotice({
        kind: 'error',
        text: e?.message || 'Не удалось объединить дубли',
      })
    } finally {
      setIsDeduplicating(false)
    }
  }

  const handleAddNewSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!newQuestion.trim() || !newAnswer.trim()) return

    setIsSubmittingNew(true)
    try {
      const kws = newQuestion
        .split(',')
        .map((k) => k.trim().toLowerCase())
        .filter(Boolean)

      const res = await apiFetch('/api/qa/update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: null,
          keywords: kws.length > 0 ? kws : [newQuestion.trim().toLowerCase()],
          answer: newAnswer.trim()
        })
      })

      if (res.ok) {
        const data = await res.json()
        if (data.answers) {
          setItems(data.answers)
        }
        setNewQuestion('')
        setNewAnswer('')
        setIsAdding(false)
      }
    } catch (e) {
      console.error('Ошибка добавления:', e)
    } finally {
      setIsSubmittingNew(false)
    }
  }

  const autoLearnedCount = useMemo(
    () => items.filter((it) => Boolean(it.auto_learned)).length,
    [items]
  )

  const needsReviewCount = useMemo(
    () => items.filter((it) => Boolean(it.needs_review)).length,
    [items]
  )

  const filteredItems = useMemo(() => {
    const q = searchQuery.toLowerCase().trim()
    return items
      .map((item, originalIndex) => ({ item, originalIndex }))
      .filter(({ item }) => {
        if (filterMode === 'auto' && !item.auto_learned) return false
        if (filterMode === 'review' && !item.needs_review) return false
        if (!q) return true
        const kwMatch = item.keywords.some((k) => k.toLowerCase().includes(q))
        const ansMatch = item.answer.toLowerCase().includes(q)
        const srcMatch = (item.source_questions || []).some((sq) => sq.toLowerCase().includes(q))
        return kwMatch || ansMatch || srcMatch
      })
      .sort((a, b) => Number(Boolean(b.item.needs_review)) - Number(Boolean(a.item.needs_review)))
  }, [items, searchQuery, filterMode])

  return (
    <div className="flex flex-col h-full min-h-0 bg-neutral-950 border border-neutral-900 rounded-none overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 bg-neutral-900 border-b border-neutral-850 shrink-0">
        <div className="flex items-center gap-2">
          <span className="text-xs font-bold uppercase tracking-wider text-white">
            Вопросы и ответы (Q&A)
          </span>
          <span className="px-2 py-0.5 text-[11px] font-mono bg-neutral-800 text-neutral-300">
            {items.length}
          </span>
          <div className="flex items-center border border-neutral-800 ml-2">
            <button
              type="button"
              onClick={() => setFilterMode('all')}
              className={`px-2 py-0.5 text-[11px] font-mono cursor-pointer transition-colors ${
                filterMode === 'all' ? 'bg-white text-neutral-950 font-bold' : 'bg-neutral-950 text-neutral-400 hover:text-white'
              }`}
            >
              Все
            </button>
            <button
              type="button"
              onClick={() => setFilterMode('auto')}
              className={`px-2 py-0.5 text-[11px] font-mono cursor-pointer transition-colors ${
                filterMode === 'auto' ? 'bg-amber-400 text-neutral-950 font-bold' : 'bg-neutral-950 text-neutral-400 hover:text-white'
              }`}
              title="Показать ответы, которые нейросеть добавила автоматически"
            >
              Авто ИИ ({autoLearnedCount})
            </button>
            {needsReviewCount > 0 && (
              <button
                type="button"
                onClick={() => setFilterMode('review')}
                className={`px-2 py-0.5 text-[11px] font-mono cursor-pointer transition-colors ${
                  filterMode === 'review'
                    ? 'bg-red-500 text-white font-bold'
                    : 'bg-red-950/50 text-red-300 hover:bg-red-900/60'
                }`}
                title="Показать вопросы, в которых нужно указать ваш точный ответ"
              >
                Требуют ответа ({needsReviewCount})
              </button>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2 flex-1 max-w-xl justify-end">
          <div className="relative flex-1">
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Поиск по вопросу или ответу..."
              className="w-full px-3 py-1 text-xs bg-neutral-950 border border-neutral-800 focus:border-neutral-500 text-neutral-200 placeholder-neutral-500 rounded-none outline-none font-mono"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery('')}
                className="absolute right-2 top-1 text-xs text-neutral-500 hover:text-white"
              >
                ✕
              </button>
            )}
          </div>

          <button
            type="button"
            onClick={handleDeduplicate}
            disabled={isDeduplicating || items.length < 2}
            className="px-3 py-1 text-xs font-medium bg-neutral-950 hover:bg-neutral-800 text-neutral-300 hover:text-white border border-neutral-800 rounded-none transition-colors shrink-0 disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
          >
            {isDeduplicating ? 'Поиск дублей...' : 'Объединить дубли'}
          </button>

          <button
            type="button"
            onClick={() => setIsAdding(!isAdding)}
            className={`px-3 py-1 text-xs font-medium rounded-none transition-colors shrink-0 ${
              isAdding
                ? 'bg-neutral-800 text-white'
                : 'bg-white hover:bg-neutral-200 text-neutral-950 font-bold'
            }`}
          >
            {isAdding ? 'Отмена' : '+ Добавить'}
          </button>
        </div>
      </div>

      {dedupNotice && (
        <div
          role="status"
          aria-live="polite"
          className={`flex items-center justify-between gap-3 px-4 py-1.5 text-xs font-mono border-b border-neutral-850 shrink-0 ${
            dedupNotice.kind === 'error'
              ? 'bg-red-950/30 text-red-300'
              : 'bg-neutral-900/60 text-neutral-300'
          }`}
        >
          <span>{dedupNotice.text}</span>
          <button
            type="button"
            onClick={() => setDedupNotice(null)}
            className="text-[11px] text-neutral-500 hover:text-white cursor-pointer"
          >
            Скрыть
          </button>
        </div>
      )}

      {isAdding && (
        <form
          onSubmit={handleAddNewSubmit}
          className="p-4 bg-neutral-900/80 border-b border-neutral-800 space-y-3"
        >
          <div className="text-xs font-bold text-white uppercase tracking-wider">
            Новый вопрос и ответ соискателя
          </div>
          <div>
            <label className="block text-[11px] text-neutral-400 mb-1 font-mono">
              Вопрос или ключевые слова (через запятую):
            </label>
            <input
              type="text"
              value={newQuestion}
              onChange={(e) => setNewQuestion(e.target.value)}
              placeholder="например: опыт с Camunda, Camunda BPM, Zeebe"
              className="w-full px-3 py-1.5 text-xs bg-neutral-950 border border-neutral-800 focus:border-neutral-500 text-white rounded-none outline-none font-sans"
              required
            />
          </div>
          <div>
            <label className="block text-[11px] text-neutral-400 mb-1 font-mono">
              Ответ соискателя (универсальный для любых языков):
            </label>
            <textarea
              value={newAnswer}
              onChange={(e) => setNewAnswer(e.target.value)}
              placeholder="Введите точный проверенный ответ соискателя..."
              rows={3}
              className="w-full px-3 py-2 text-xs bg-neutral-950 border border-neutral-800 focus:border-neutral-500 text-white rounded-none outline-none font-sans resize-y"
              required
            />
          </div>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setIsAdding(false)}
              className="px-3 py-1 text-xs bg-neutral-800 text-neutral-300 hover:text-white rounded-none"
            >
              Отмена
            </button>
            <button
              type="submit"
              disabled={isSubmittingNew}
              className="px-4 py-1 text-xs bg-white hover:bg-neutral-200 text-neutral-950 font-bold rounded-none disabled:opacity-50"
            >
              {isSubmittingNew ? 'Сохранение...' : 'Сохранить вопрос'}
            </button>
          </div>
        </form>
      )}

      <div className="flex-1 min-h-0 overflow-y-auto p-4 space-y-3 divide-y divide-neutral-900">
        {isLoading && items.length === 0 ? (
          <div className="text-center py-16 text-neutral-500 text-xs font-mono">
            Загрузка базы проверенных знаний...
          </div>
        ) : errorMessage && items.length === 0 ? (
          <div className="text-center py-16 space-y-3">
            <div className="text-red-400 text-xs font-mono">
              {errorMessage}
            </div>
            <button
              type="button"
              onClick={loadQa}
              className="px-4 py-1.5 bg-white hover:bg-neutral-200 text-neutral-950 font-bold text-xs rounded-none cursor-pointer"
            >
              Повторить загрузку
            </button>
          </div>
        ) : filteredItems.length === 0 ? (
          <div className="text-center py-16 text-neutral-500 text-xs font-mono">
            {searchQuery
              ? 'По запросу ничего не найдено.'
              : 'База вопросов и ответов пуста.'}
          </div>
        ) : (
          filteredItems.map(({ item, originalIndex }) => {
            const isEdited =
              editedAnswers[originalIndex] !== undefined &&
              editedAnswers[originalIndex] !== item.answer
            const currentVal = editedAnswers[originalIndex] ?? item.answer
            const status = saveStatuses[originalIndex]

            const mainTitle = item.keywords[0]
              ? item.keywords[0].charAt(0).toUpperCase() + item.keywords[0].slice(1)
              : 'Вопрос соискателю'

            return (
              <div
                key={originalIndex}
                className="pt-3 first:pt-0 space-y-2 group"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-xs font-bold text-neutral-200">
                      {mainTitle}
                    </span>
                    {item.needs_review && (
                      <span
                        className="text-[10px] font-mono uppercase px-1.5 py-0.5 bg-red-500/20 text-red-300 border border-red-500/40"
                        title="В резюме не было точного значения — укажите ваш ответ и сохраните"
                      >
                        Требует ответа
                      </span>
                    )}
                    {item.auto_learned && !item.needs_review && (
                      <span
                        className="text-[10px] font-mono uppercase px-1.5 py-0.5 bg-amber-500/20 text-amber-300 border border-amber-500/40"
                        title="Ответ сгенерирован нейросетью — сохраните при правке, чтобы подтвердить"
                      >
                        Авто от ИИ
                      </span>
                    )}
                    {item.keywords.length > 1 && (
                      <div className="flex items-center gap-1 flex-wrap">
                        {item.keywords.slice(1, 4).map((kw, ki) => (
                          <span
                            key={ki}
                            className="text-[10px] font-mono text-neutral-400 bg-neutral-900 px-1.5 py-0.5 border border-neutral-850"
                          >
                            {kw}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>

                  <div className="flex items-center gap-2">
                    {status === 'saving' && (
                      <span className="text-[11px] font-mono text-neutral-400 animate-pulse">
                        Сохранение...
                      </span>
                    )}
                    {status === 'saved' && (
                      <span className="text-[11px] font-mono text-white font-bold">
                        ✓ Сохранено
                      </span>
                    )}
                    {status === 'error' && (
                      <span className="text-[11px] font-mono text-red-400">
                        Ошибка
                      </span>
                    )}
                    {item.auto_learned && !isEdited && (
                      <button
                        type="button"
                        onClick={() => handleSave(originalIndex)}
                        className="text-[11px] text-amber-300 hover:text-white font-mono cursor-pointer px-1.5 py-0.5 border border-amber-500/40 hover:border-white transition-colors"
                        title="Подтвердить ответ без изменений (убрать метку Авто от ИИ)"
                      >
                        ✓ Подтвердить
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => handleDelete(originalIndex)}
                      className="text-[11px] text-neutral-500 hover:text-red-400 opacity-0 group-hover:opacity-100 transition-opacity font-mono cursor-pointer"
                      title="Удалить"
                    >
                      Удалить
                    </button>
                  </div>
                </div>

                <div>
                  <textarea
                    value={currentVal}
                    onChange={(e) => handleTextChange(originalIndex, e.target.value)}
                    placeholder={
                      item.needs_review
                        ? 'Введите точный ответ (зарплата, виза, срок выхода и т.д.) и нажмите Сохранить...'
                        : undefined
                    }
                    rows={2}
                    className={`w-full px-3 py-2 text-xs font-sans bg-neutral-900 border rounded-none outline-none transition-colors resize-y leading-relaxed ${
                      isEdited
                        ? 'border-white text-white bg-neutral-850'
                        : item.needs_review
                          ? 'border-red-800/70 text-neutral-200 focus:border-red-400 focus:text-white'
                          : 'border-neutral-800 text-neutral-300 focus:border-neutral-500 focus:text-white'
                    }`}
                  />
                </div>

                {item.source_questions && item.source_questions.length > 0 && (
                  <div className="text-[11px] font-mono text-neutral-500 bg-neutral-900/50 px-2.5 py-1.5 border border-neutral-900 space-y-0.5">
                    <div className="text-neutral-400">Заданные вопросы ({item.source_questions.length}):</div>
                    {item.source_questions.map((sq, si) => (
                      <div key={si} className="truncate" title={sq}>
                        • {sq}
                      </div>
                    ))}
                  </div>
                )}

                {isEdited && (
                  <div className="flex items-center justify-end gap-2 pt-1">
                    <button
                      type="button"
                      onClick={() => handleCancel(originalIndex)}
                      className="px-2.5 py-1 text-xs bg-neutral-800 hover:bg-neutral-700 text-neutral-300 rounded-none transition-colors"
                    >
                      Отмена
                    </button>
                    <button
                      type="button"
                      onClick={() => handleSave(originalIndex)}
                      className="px-3 py-1 text-xs bg-white hover:bg-neutral-200 text-neutral-950 font-bold rounded-none transition-colors shadow"
                    >
                      Сохранить ответ
                    </button>
                  </div>
                )}
              </div>
            )
          })
        )}
      </div>

      <div className="px-4 py-2 bg-neutral-900 border-t border-neutral-850 flex items-center justify-between text-[11px] text-neutral-400 font-mono">
        <span>Все изменения сохраняются в qa_answers.json и сразу активны в нейросети</span>
        <span>{filteredItems.length} из {items.length}</span>
      </div>
    </div>
  )
}
