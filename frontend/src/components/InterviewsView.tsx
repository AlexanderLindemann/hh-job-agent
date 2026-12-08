import React, { useState } from 'react'
import { type BotInterview } from './InterviewsModal'
import { apiFetch } from '@/lib/api'

interface InterviewsViewProps {
  interviews: BotInterview[]
  onUpdateInterviews?: (items: BotInterview[]) => void
}

export const InterviewsView: React.FC<InterviewsViewProps> = ({
  interviews,
  onUpdateInterviews
}) => {
  const [deletingIndex, setDeletingIndex] = useState<number | null>(null)
  const [isClearingAll, setIsClearingAll] = useState(false)

  const handleOpenUrl = async (url: string) => {
    try {
      await apiFetch('/api/open_url', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url })
      })
    } catch {
      window.open(url, '_blank')
    }
  }

  const handleDelete = async (item: BotInterview, idx: number) => {
    setDeletingIndex(idx)

    // Оптимистичное обновление UI
    const updated = interviews.filter((_, i) => i !== idx)
    if (onUpdateInterviews) {
      onUpdateInterviews(updated)
    }

    try {
      const res = await apiFetch('/api/interviews/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: idx,
          timestamp: item.timestamp,
          url: item.url,
          company: item.company,
          vacancy: item.vacancy
        })
      })

      if (res.ok) {
        const data = await res.json()
        if (data && Array.isArray(data.interviews) && onUpdateInterviews) {
          onUpdateInterviews(data.interviews)
        }
      }
    } catch (err) {
      console.error('Ошибка удаления карточки интервью:', err)
    } finally {
      setDeletingIndex(null)
    }
  }

  const handleClearAll = async () => {
    if (!window.confirm('Очистить все карточки собеседований и вопросов?')) return
    setIsClearingAll(true)
    if (onUpdateInterviews) {
      onUpdateInterviews([])
    }
    try {
      const res = await apiFetch('/api/interviews/clear', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' }
      })
      if (res.ok) {
        const data = await res.json()
        if (data && Array.isArray(data.interviews) && onUpdateInterviews) {
          onUpdateInterviews(data.interviews)
        }
      }
    } catch (err) {
      console.error('Ошибка полной очистки интервью:', err)
    } finally {
      setIsClearingAll(false)
    }
  }

  const formatDate = (dateStr?: string, timestamp?: string): string => {
    const raw = timestamp || dateStr
    if (!raw) return ''
    try {
      const d = new Date(raw)
      if (!isNaN(d.getTime())) {
        return d.toLocaleString('ru-RU', {
          day: 'numeric',
          month: 'short',
          hour: '2-digit',
          minute: '2-digit'
        })
      }
    } catch {
      // Игнорируем ошибку парсинга
    }
    return raw
  }

  const renderMessageWithLinks = (text: string) => {
    const urlRegex = /(https?:\/\/[^\s]+|tg:\/\/[^\s]+)/g
    const parts = text.split(urlRegex)
    return parts.map((part, index) => {
      if (part.match(urlRegex)) {
        // Очищаем от возможных завершающих знаков препинания
        const cleanUrl = part.replace(/[.,;!?]+$/, '')
        const trailing = part.slice(cleanUrl.length)
        return (
          <React.Fragment key={index}>
            <a
              href={cleanUrl}
              onClick={(e) => {
                e.preventDefault()
                handleOpenUrl(cleanUrl)
              }}
              className="text-cyan-400 hover:text-cyan-300 underline font-mono break-all cursor-pointer inline"
              title={`Открыть ${cleanUrl}`}
            >
              {cleanUrl}
            </a>
            {trailing}
          </React.Fragment>
        )
      }
      return part
    })
  }

  return (
    <div className="flex flex-col h-full min-h-0 bg-neutral-950 border border-neutral-900 rounded-none overflow-hidden">
      {/* Список карточек без лишних верхних шапок и поисковых строк */}
      <div className="flex-1 min-h-0 overflow-y-auto p-4 space-y-3.5">
        {interviews.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-20 text-center space-y-2">
            <div className="w-8 h-8 rounded-full bg-neutral-900 border border-neutral-800 flex items-center justify-center text-emerald-400 text-sm">
              ✓
            </div>
            <div className="text-xs font-semibold text-neutral-300">
              Нет активных собеседований или неотвеченных вопросов
            </div>
            <div className="text-[11px] text-neutral-500 font-mono">
              Все отклики отработаны. Новые диалоги от работодателей появятся здесь автоматически.
            </div>
          </div>
        ) : (
          interviews.map((item, idx) => {
            const chatLink = item.chat_url || (item.url?.includes('/chat') ? item.url : (item.url || 'https://hh.ru/chat'))
            const hasSeparateVacUrl = item.url && !item.url.includes('/chat') && item.chat_url && item.url !== item.chat_url
            const formattedTime = formatDate(item.date, item.timestamp)
            const isDeleting = deletingIndex === idx

            return (
              <div
                key={item.timestamp || idx}
                className={`p-4 bg-neutral-900/60 border border-neutral-850 rounded-none transition-all duration-200 hover:border-neutral-700 space-y-3 ${
                  isDeleting ? 'opacity-40 pointer-events-none' : ''
                }`}
              >
                {/* Верхняя строка карточки: Компания, должность и кнопки действий */}
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="space-y-1 min-w-0 flex-1">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-semibold text-neutral-100 text-xs">
                        {item.company || 'Компания не указана'}
                      </span>
                      {item.reason && (
                        <span className="px-2 py-0.5 text-[10px] font-mono bg-neutral-800/80 text-neutral-300 border border-neutral-750">
                          {item.reason}
                        </span>
                      )}
                    </div>
                    <div className="text-[11px] text-neutral-400 font-sans">
                      Должность: <span className="text-neutral-200">{item.vacancy || 'Не указана'}</span>
                    </div>
                  </div>

                  {/* Блок лаконичных действий: Ответить и Отработано (удалить) */}
                  <div className="flex items-center gap-2 shrink-0">
                    {/* Ссылка/кнопка чтобы самому ответить */}
                    {chatLink && (
                      <button
                        type="button"
                        onClick={() => handleOpenUrl(chatLink)}
                        className="inline-flex items-center gap-1.5 px-3 py-1 text-xs font-medium text-neutral-200 hover:text-white bg-neutral-800 hover:bg-neutral-700 border border-neutral-700 transition-colors cursor-pointer rounded-none"
                        title="Открыть чат на HH.ru и ответить работодателю"
                      >
                        <span>Ответить в чате</span>
                        <span className="text-neutral-400">↗</span>
                      </button>
                    )}

                    {hasSeparateVacUrl && (
                      <button
                        type="button"
                        onClick={() => handleOpenUrl(item.url!)}
                        className="text-[11px] text-neutral-400 hover:text-neutral-200 underline font-mono cursor-pointer"
                        title="Посмотреть описание вакансии"
                      >
                        Вакансия
                      </button>
                    )}

                    {/* Лаконичная гармоничная кнопка удаления уведомления */}
                    <button
                      type="button"
                      onClick={() => handleDelete(item, idx)}
                      disabled={isDeleting}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-mono text-neutral-400 hover:text-white bg-neutral-900 hover:bg-neutral-800 border border-neutral-800 hover:border-neutral-600 transition-colors cursor-pointer rounded-none"
                      title="Удалить уведомление (вакансия отработана)"
                    >
                      <span className="text-emerald-400 font-bold">✓</span>
                      <span>Отработано</span>
                    </button>
                  </div>
                </div>

                {/* Полный текст переписки без сокращений */}
                {item.message ? (
                  <div className="p-3 bg-neutral-950 border border-neutral-900 text-neutral-200 text-xs font-sans leading-relaxed whitespace-pre-wrap select-text selection:bg-neutral-800">
                    {renderMessageWithLinks(item.message)}
                  </div>
                ) : (
                  <div className="p-2.5 bg-neutral-950 border border-neutral-900 text-neutral-500 text-xs italic">
                    Текст сообщения пуст или не был сохранен
                  </div>
                )}

                {/* Нижняя строчка карточки: дата и отметка времени */}
                {formattedTime && (
                  <div className="flex items-center justify-between text-[10px] text-neutral-500 font-mono pt-0.5">
                    <span>HH.ru диалог</span>
                    <span>{formattedTime}</span>
                  </div>
                )}
              </div>
            )
          })
        )}
      </div>

      {/* Лаконичный нижний статус */}
      {interviews.length > 0 && (
        <div className="px-4 py-2 bg-neutral-900 border-t border-neutral-850 flex items-center justify-between text-[11px] text-neutral-400 font-mono shrink-0">
          <span>Активных карточек: {interviews.length}</span>
          {interviews.length > 1 && (
            <button
              type="button"
              onClick={handleClearAll}
              disabled={isClearingAll}
              className="text-[11px] text-neutral-500 hover:text-red-400 transition-colors cursor-pointer disabled:opacity-50"
              title="Очистить все отработанные уведомления"
            >
              {isClearingAll ? 'Очистка...' : 'Очистить все'}
            </button>
          )}
        </div>
      )}
    </div>
  )
}
