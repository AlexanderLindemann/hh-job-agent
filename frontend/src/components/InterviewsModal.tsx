import React from 'react'

export interface BotInterview {
  company?: string
  vacancy?: string
  url?: string
  chat_url?: string
  chat_id?: string
  message?: string
  date?: string
  timestamp?: string
  reason?: string
}

interface InterviewsModalProps {
  interviews: BotInterview[]
  isOpen: boolean
  onClose: () => void
}

export const InterviewsModal: React.FC<InterviewsModalProps> = ({
  interviews,
  isOpen,
  onClose
}) => {
  if (!isOpen) return null

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/85">
      <div className="relative w-full max-w-2xl max-h-[80vh] flex flex-col bg-neutral-900 rounded-none overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between px-5 py-4 bg-neutral-950">
          <div>
            <h3 className="font-semibold text-neutral-100 text-sm">
              Приглашения на интервью в боте
            </h3>
            <p className="text-xs text-neutral-400">
              Работодатели с чат-ботами или первичными ссылками на интервью
            </p>
          </div>
          <button
            onClick={onClose}
            className="px-3 py-1 text-xs bg-neutral-800 text-neutral-200 hover:text-white hover:bg-neutral-700 transition-colors rounded-none font-medium"
          >
            Закрыть
          </button>
        </div>

        {/* List */}
        <div className="flex-1 overflow-y-auto p-5 space-y-2.5">
          {interviews.length === 0 ? (
            <div className="text-center py-12 text-neutral-500 text-xs">
              Пока нет сохраненных приглашений в боте.
            </div>
          ) : (
            interviews.map((item, idx) => (
              <div
                key={idx}
                className="p-3.5 bg-neutral-950 space-y-2 text-xs rounded-none"
              >
                <div className="flex items-start justify-between gap-3">
                  <span className="font-semibold text-neutral-200">
                    {item.company || 'Компания не указана'}
                  </span>
                  {item.url && (
                    <a
                      href={item.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-neutral-300 underline hover:text-white"
                    >
                      Открыть вакансию →
                    </a>
                  )}
                </div>

                <div className="text-neutral-400">
                  Должность: {item.vacancy || 'Не указана'}
                </div>

                {item.message && (
                  <div className="p-2.5 bg-neutral-900 text-neutral-300 whitespace-pre-wrap">
                    {item.message}
                  </div>
                )}
              </div>
            ))
          )}
        </div>

        {/* Footer */}
        <div className="px-5 py-3 bg-neutral-950 text-right">
          <button
            onClick={onClose}
            className="px-4 py-1.5 bg-neutral-800 hover:bg-neutral-700 text-neutral-200 text-xs font-medium transition-colors rounded-none"
          >
            Закрыть
          </button>
        </div>
      </div>
    </div>
  )
}
