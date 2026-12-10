import React, { useEffect, useRef, useState } from 'react'
import { FileText, Check, HelpCircle, ArrowUp, ChevronDown, ChevronUp } from 'lucide-react'
import { apiFetch } from '@/lib/api'

export interface VacancyItem {
  title: string
  company: string
  url: string
  time?: string
  date_time?: string
  is_successful: boolean
  is_error?: boolean
  is_manual?: boolean
  score?: string
  lang?: string
  status?: string
  reason?: string
  verdict?: string
  cover_letter?: string
  details?: string
}

export interface PlatformStat {
  applied: number
  scanned: number
  vacancies?: VacancyItem[]
}

export interface DayStat {
  date: string
  applied: number
  scanned: number
  platforms: Record<string, PlatformStat>
}

interface DailyStatsCarouselProps {
  stats: DayStat[]
  onVacancyLogSelect?: (v: VacancyItem, platform: string) => void
  onManualApply?: (url: string, platform: string, vacancy: VacancyItem) => Promise<void>
  totalApplied?: number
}

function formatDateLabel(dateStr: string): string {
  try {
    const parts = dateStr.split('-')
    if (parts.length === 3) {
      const year = parts[0]
      const monthIndex = parseInt(parts[1], 10) - 1
      const day = parseInt(parts[2], 10)
      const months = [
        'янв', 'фев', 'мар', 'апр', 'май', 'июн',
        'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'
      ]
      return `${day} ${months[monthIndex] || parts[1]} ${year}`
    }
    return dateStr
  } catch {
    return dateStr
  }
}

interface DayCardProps {
  day: DayStat
  isLatest: boolean
  isMobile?: boolean
  isExpanded?: boolean
  onToggleExpand?: () => void
  onVacancyLogSelect?: (v: VacancyItem, platform: string) => void
  onManualApply?: (url: string, platform: string, vacancy: VacancyItem) => Promise<void>
}

const DayCard: React.FC<DayCardProps> = ({
  day,
  isLatest,
  isMobile = false,
  isExpanded = true,
  onToggleExpand,
  onVacancyLogSelect,
  onManualApply
}) => {
  const [selectedPlatform, setSelectedPlatform] = useState<string | null>(null)
  const [isFlipped, setIsFlipped] = useState(false)
  const [activeTooltipIndex, setActiveTooltipIndex] = useState<number | null>(null)
  const [copiedIndex, setCopiedIndex] = useState<number | null>(null)
  const [submittingUrls, setSubmittingUrls] = useState<Set<string>>(new Set())
  const [manualAppliedUrls, setManualAppliedUrls] = useState<Set<string>>(new Set())

  const handleOpenPlatform = (plat: string) => {
    setSelectedPlatform(plat)
    setActiveTooltipIndex(null)
    setIsFlipped(true)
  }

  const handleClose = () => {
    // Плавно закрываем, не сбрасывая selectedPlatform, чтобы не было мерцания
    setIsFlipped(false)
    setActiveTooltipIndex(null)
  }

  const handleManualApply = async (e: React.MouseEvent, v: VacancyItem) => {
    e.preventDefault()
    e.stopPropagation()
    if (!v.url || submittingUrls.has(v.url) || manualAppliedUrls.has(v.url) || v.is_manual) return

    setSubmittingUrls((prev) => new Set(prev).add(v.url))
    try {
      if (onManualApply && selectedPlatform) {
        await onManualApply(v.url, selectedPlatform, v)
      } else {
        const res = await apiFetch('/api/vacancies/mark_manual', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            url: v.url,
            title: v.title,
            company: v.company,
            platform: selectedPlatform,
            date: day.date
          })
        })
        if (!res.ok) {
          throw new Error('Ошибка сохранения')
        }
      }
      setManualAppliedUrls((prev) => new Set(prev).add(v.url))
      setActiveTooltipIndex(null)
    } catch (err) {
      console.error('Ошибка ручного отклика:', err)
      alert('Не удалось зафиксировать ручной отклик.')
    } finally {
      setSubmittingUrls((prev) => {
        const next = new Set(prev)
        next.delete(v.url)
        return next
      })
    }
  }

  const sortedPlatforms = Object.entries(day.platforms).sort(
    (a, b) => b[1].scanned - a[1].scanned
  )

  const rawVacancies =
    selectedPlatform && day.platforms[selectedPlatform]?.vacancies
      ? day.platforms[selectedPlatform].vacancies
      : []

  // Сортировка: сначала успешно отправленные, затем с ошибками, затем всё остальное
  // Внутри каждой группы — самые свежие сверху (по убыванию date_time/time)
  const sortedVacancies = [...rawVacancies].sort((a, b) => {
    const getPriority = (v: VacancyItem) => {
      const st = (v.status || '').toUpperCase()
      const rs = (v.reason || '').toUpperCase()
      const isSucc =
        v.is_manual ||
        manualAppliedUrls.has(v.url) ||
        v.is_successful ||
        st.includes('УСПЕШНО') ||
        st.includes('ОТПРАВЛЕН')
      if (isSucc) {
        return 0 // Успешно отправленные — ПЕРВЫМИ
      }
      if (
        v.is_error ||
        st.includes('ОШИБК') ||
        st.includes('НЕ УДАЛОСЬ') ||
        st.includes('FAIL') ||
        st.includes('ERROR') ||
        rs.includes('ОШИБК')
      ) {
        return 1 // Ошибочные отклики — вторыми (для возможности ручного доотклика)
      }
      return 2 // Всё остальное (пропущенные по скорингу и т.д.) — третьими
    }
    const prioDiff = getPriority(a) - getPriority(b)
    if (prioDiff !== 0) {
      return prioDiff
    }

    // Внутри группы: самые свежие сверху
    const dtA = a.date_time || a.time || ''
    const dtB = b.date_time || b.time || ''
    return dtB.localeCompare(dtA)
  })

  if (isMobile && !isExpanded) {
    return (
      <button
        type="button"
        onClick={onToggleExpand}
        aria-expanded={false}
        title="Развернуть статистику за день"
        className={`w-[196px] h-[64px] shrink-0 snap-start select-none px-3 py-2 flex flex-col justify-between text-left rounded-none transition-colors cursor-pointer ${
          isLatest
            ? 'bg-neutral-200 text-neutral-900 hover:bg-neutral-100'
            : 'bg-neutral-900 text-neutral-100 hover:bg-neutral-850'
        }`}
      >
        <div className="w-full flex items-center justify-between gap-2 text-xs font-mono">
          <span className={`font-bold truncate ${isLatest ? 'text-neutral-950' : 'text-neutral-100'}`}>
            {formatDateLabel(day.date)}
          </span>
          <ChevronDown className={`w-3.5 h-3.5 shrink-0 ${isLatest ? 'text-neutral-600' : 'text-neutral-400'}`} />
        </div>
        <div className="flex items-baseline gap-1.5 font-mono">
          <span className={`text-lg font-bold leading-none ${isLatest ? 'text-neutral-950' : 'text-white'}`}>
            {day.applied}
          </span>
          <span className={`text-[11px] leading-none ${isLatest ? 'text-neutral-700' : 'text-neutral-400'}`}>
            ({day.scanned})
          </span>
        </div>
      </button>
    )
  }

  return (
    <div className="w-[310px] h-[250px] shrink-0 perspective-1000 snap-start select-none">
      <div
        className={`relative w-full h-full transition-transform duration-500 transform-style-3d ${
          isFlipped ? 'rotate-y-180' : ''
        }`}
      >
        {/* ЛИЦЕВАЯ СТОРОНА КАРТОЧКИ */}
        <div
          className={`absolute inset-0 backface-hidden overflow-hidden p-3.5 flex flex-col rounded-none transition-colors ${
            isLatest
              ? 'bg-neutral-200 text-neutral-900'
              : 'bg-neutral-900 text-neutral-100 hover:bg-neutral-850'
          }`}
        >
          {/* Дата и общее количество (верхняя строка) */}
          <div
            onClick={isMobile ? onToggleExpand : undefined}
            className={`flex items-center justify-between text-xs font-mono h-4 shrink-0 ${
              isMobile ? 'cursor-pointer' : ''
            }`}
          >
            <span
              className={`font-bold ${
                isLatest ? 'text-neutral-950' : 'text-neutral-100'
              }`}
            >
              {formatDateLabel(day.date)}
            </span>
            <div className="flex items-center gap-1.5">
              <span
                className={`text-[10px] ${
                  isLatest ? 'text-neutral-600' : 'text-neutral-500'
                }`}
              >
                Всего: {day.scanned}
              </span>
              {isMobile && (
                <ChevronUp className={`w-3.5 h-3.5 shrink-0 ${isLatest ? 'text-neutral-600' : 'text-neutral-400'}`} />
              )}
            </div>
          </div>

          {/* Основная цифра откликов (фиксированная высота и отступ — ВСЕГДА на одном уровне во всех карточках) */}
          <div className="h-9 my-2 flex items-baseline gap-2 shrink-0">
            <span
              className={`text-2xl font-bold font-mono tracking-tight ${
                isLatest ? 'text-neutral-950' : 'text-white'
              }`}
            >
              {day.applied}
            </span>
            <span
              className={`text-xs font-mono ${
                isLatest ? 'text-neutral-700' : 'text-neutral-400'
              }`}
            >
              ({day.scanned})
            </span>
          </div>

          {/* Список площадок (flex-1 min-h-0 с overflow-y-auto — min-h-0 обязателен, иначе flex-элемент не сжимается и скролл не работает) */}
          <div
            className={`flex-1 min-h-0 overflow-y-auto pt-2 border-t space-y-1.5 scrollbar-none ${
              isLatest ? 'border-neutral-300' : 'border-neutral-800'
            }`}
          >
            {sortedPlatforms.map(([plat, counts]) => (
              <div
                key={plat}
                onClick={() => handleOpenPlatform(plat)}
                className={`flex items-center justify-between text-xs font-mono cursor-pointer transition-colors ${
                  isLatest
                    ? 'hover:bg-neutral-300 text-neutral-900'
                    : 'hover:bg-neutral-800 text-neutral-300 hover:text-white'
                }`}
                title={`Посмотреть вакансии на ${plat}`}
              >
                <span className="truncate pr-2">{plat}</span>
                <div className="shrink-0 space-x-1">
                  <span
                    className={`font-semibold ${
                      isLatest ? 'text-neutral-950' : 'text-white'
                    }`}
                  >
                    {counts.applied}
                  </span>
                  <span
                    className={`text-[11px] ${
                      isLatest ? 'text-neutral-600' : 'text-neutral-500'
                    }`}
                  >
                    ({counts.scanned})
                  </span>
                </div>
              </div>
            ))}

            {/* Нулевой день (новый пользователь без истории): явный плейсхолдер вместо пустой области */}
            {sortedPlatforms.length === 0 && (
              <div className="text-[11px] font-mono text-neutral-500 py-2 text-center">
                Нет откликов
              </div>
            )}
          </div>
        </div>

        {/* ОБРАТНАЯ СТОРОНА КАРТОЧКИ (ПЕРЕВЕРНУТАЯ) */}
        <div
          className={`absolute inset-0 backface-hidden rotate-y-180 overflow-hidden p-3.5 flex flex-col rounded-none transition-colors ${
            isLatest
              ? 'bg-neutral-200 text-neutral-900'
              : 'bg-neutral-900 text-neutral-100'
          }`}
        >
          {/* Шапка: Кнопка Назад СЛЕВА, название площадки, количество */}
          <div className="flex items-center gap-2 pb-1.5 text-xs font-mono shrink-0">
                <button
                  type="button"
                  onClick={handleClose}
                  className={`px-1.5 py-0.5 text-xs font-mono transition-colors rounded-none cursor-pointer ${
                    isLatest
                      ? 'hover:bg-neutral-300 text-neutral-900 font-bold'
                      : 'hover:bg-neutral-800 text-neutral-300 hover:text-white font-bold'
                  }`}
                  title="Назад"
                >
                  ←
                </button>
                <span className="font-bold truncate flex-1">{selectedPlatform}</span>
                <span className="text-[10px] text-neutral-500 shrink-0 font-mono">
                  {sortedVacancies.length}
                </span>
              </div>

          {/* Список вакансий: сперва успешно отправленные, затем ошибки, затем остальные */}
          <div
            className={`flex-1 min-h-0 overflow-y-auto space-y-1 py-1 pr-1 text-xs font-mono ${
              isLatest ? 'scroll-light' : 'scroll-dark'
            }`}
          >
            {sortedVacancies.length > 0 ? (
              sortedVacancies.map((v, i) => {
                const isManual =
                  v.is_manual ||
                  manualAppliedUrls.has(v.url) ||
                  (v.status || '').toUpperCase().includes('ВРУЧНУЮ')

                const isSuccess =
                  isManual ||
                  v.is_successful ||
                  (v.status || '').toUpperCase().includes('УСПЕШНО') ||
                  (v.status || '').toUpperCase().includes('ОТПРАВЛЕН')

                const isError =
                  !isSuccess && (
                    v.is_error ||
                    (v.status || '').toUpperCase().includes('ОШИБК') ||
                    (v.status || '').toUpperCase().includes('НЕ УДАЛОСЬ')
                  )

                const isPending = submittingUrls.has(v.url)
                const isNearBottom = i > 0 && i >= sortedVacancies.length - 2

                // Вакансия подошла, если оценка нейросети score >= 7/10 (строго по оценке, без поиска по ключевым словам)
                const scoreVal = parseInt(String(v.score || '').split('/')[0].trim(), 10)
                const isSuitable = !isNaN(scoreVal) && scoreVal >= 7

                // Кнопка стрелки вверх отображается ТОЛЬКО если вакансия подошла нейросети, но система не смогла откликнуться (либо уже отправлена вручную)
                const showManualApplyButton = (isSuitable && !isSuccess) || isManual

                return (
                  <div
                    key={i}
                    className={`relative flex items-center justify-between gap-1.5 py-1 px-1 transition-colors ${
                      isLatest
                        ? 'hover:bg-neutral-300/50 text-neutral-900'
                        : 'hover:bg-neutral-800/50 text-neutral-200'
                    }`}
                  >
                    {/* Вакансия в одну строку (без названия компании) */}
                    <a
                      href={v.url}
                      target="_blank"
                      rel="noreferrer"
                      className={`font-medium text-[11px] truncate flex-1 min-w-0 ${
                        isLatest ? 'text-neutral-950 hover:underline' : 'text-neutral-100 hover:underline'
                      }`}
                      title={v.company ? `${v.title} · ${v.company}` : v.title}
                    >
                      {v.title}
                    </a>

                    {/* Статус (только галочка при успехе), Стрелка вверх (ручной отклик), Вопросик (Причина), Логи (иконка) */}
                    <div className="flex items-center gap-1 shrink-0">
                      <span
                        className={`text-xs font-mono font-bold shrink-0 ${
                          isError
                            ? 'text-neutral-400'
                            : isSuccess
                            ? isLatest
                              ? 'text-neutral-950'
                              : 'text-white'
                            : 'text-neutral-500'
                        }`}
                        title={
                          isManual
                            ? 'Отклик отправлен вручную'
                            : isSuccess
                            ? 'Отклик отправлен'
                            : isError
                            ? 'Ошибка'
                            : 'Пропущено'
                        }
                      >
                        {isError ? '✕' : isSuccess ? '✓' : '—'}
                      </span>

                      {/* Кнопка ручного отклика: Стрелка вверх (ТОЛЬКО для подходящих вакансий, где отклик не удался, либо уже отправлено вручную) */}
                      {showManualApplyButton && (
                        <button
                          type="button"
                          disabled={isPending || isManual}
                          onClick={(e) => handleManualApply(e, v)}
                          className={`p-1 transition-colors shrink-0 ${
                            isManual
                              ? isLatest
                                ? 'text-neutral-950 font-bold cursor-default'
                                : 'text-white font-bold cursor-default'
                              : isPending
                              ? 'opacity-40 cursor-wait'
                              : isLatest
                              ? 'text-neutral-500 hover:text-neutral-950 cursor-pointer'
                              : 'text-neutral-400 hover:text-white cursor-pointer'
                          }`}
                          title={
                            isManual
                              ? 'Отклик отправлен вручную администратором'
                              : isPending
                              ? 'Сохранение...'
                              : 'Отметить ручной отклик администратора'
                          }
                        >
                          <ArrowUp className="w-3.5 h-3.5" />
                        </button>
                      )}

                      {/* Кнопка с вопросиком: ТОЛЬКО если отклик НЕ успешный */}
                      {!isSuccess && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.preventDefault()
                            setActiveTooltipIndex(activeTooltipIndex === i ? null : i)
                          }}
                          className={`p-1 transition-colors cursor-pointer shrink-0 ${
                            activeTooltipIndex === i
                              ? isLatest
                                ? 'text-neutral-950 font-bold'
                                : 'text-white font-bold'
                              : isLatest
                              ? 'text-neutral-500 hover:text-neutral-950'
                              : 'text-neutral-400 hover:text-white'
                          }`}
                          title="Причина"
                        >
                          <HelpCircle className="w-3.5 h-3.5" />
                        </button>
                      )}

                      {/* Кнопка [Логи]: Иконка вместо квадрата с надписью */}
                      <button
                        type="button"
                        onClick={(e) => {
                          e.preventDefault()
                          const logParts = [
                            `=== ЛОГИ ВАКАНСИИ [${selectedPlatform}] ===`,
                            `Вакансия: ${v.title}`,
                            `Компания: ${v.company}`,
                            `URL: ${v.url}`,
                            `Оценка: ${v.score || '-'}`,
                            `Язык: ${v.lang || '-'}`,
                            `Статус: ${isManual ? 'УСПЕШНО (ВРУЧНУЮ)' : (v.status || (isSuccess ? 'УСПЕШНО' : 'ОТКЛОНЕНО'))}`,
                            isManual ? 'Причина: Отклик успешно отправлен вручную пользователем' : (v.reason ? `Причина: ${v.reason}` : ''),
                            v.verdict ? `Размышления / Вердикт нейросети:\n${v.verdict}` : '',
                            v.details ? `Детали выполнения шагов:\n${v.details}` : '',
                            v.cover_letter ? `Сопроводительное письмо:\n${v.cover_letter}` : ''
                          ].filter(Boolean).join('\n')
                          navigator.clipboard.writeText(logParts)
                          setCopiedIndex(i)
                          setTimeout(() => setCopiedIndex(null), 1500)
                          if (selectedPlatform && onVacancyLogSelect) {
                            onVacancyLogSelect(v, selectedPlatform)
                          }
                        }}
                        className={`p-1 transition-colors cursor-pointer shrink-0 ${
                          copiedIndex === i
                            ? isLatest
                              ? 'text-neutral-950'
                              : 'text-white'
                            : isLatest
                            ? 'text-neutral-500 hover:text-neutral-900'
                            : 'text-neutral-400 hover:text-white'
                        }`}
                        title={copiedIndex === i ? 'Скопировано!' : 'Логи'}
                      >
                        {copiedIndex === i ? (
                          <Check className="w-3.5 h-3.5" />
                        ) : (
                          <FileText className="w-3.5 h-3.5" />
                        )}
                      </button>
                    </div>

                    {/* Tooltip причины по клику (absolute popover, не сдвигает и не меняет размер карточки) */}
                    {activeTooltipIndex === i && !isSuccess && (
                      <div
                        className={`absolute right-1 z-30 w-64 p-2 text-[10px] leading-tight border shadow-xl select-text max-h-48 overflow-y-auto ${
                          isNearBottom ? 'bottom-7' : 'top-7'
                        } ${
                          isLatest
                            ? 'bg-neutral-100 border-neutral-400 text-neutral-950 shadow-black/20'
                            : 'bg-neutral-900 border-neutral-700 text-neutral-200 shadow-black/60'
                        }`}
                      >
                        <div className="flex items-center justify-between pb-1 mb-1 border-b border-neutral-700/40">
                          <span className="font-bold">Причина решения:</span>
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation()
                              setActiveTooltipIndex(null)
                            }}
                            className="text-neutral-400 hover:text-white px-1 font-bold text-[10px] leading-none cursor-pointer"
                            title="Закрыть"
                          >
                            ✕
                          </button>
                        </div>
                        <div className="break-words space-y-1">
                          <div>{v.reason || v.status || 'Причина не указана'}</div>
                          {v.details && (
                            <div className="pt-1 border-t border-neutral-700/30 text-[9px] text-neutral-400 whitespace-pre-wrap">
                              <span className="font-bold text-neutral-300">Детали шагов: </span>
                              {v.details}
                            </div>
                          )}
                          {v.verdict && (
                            <div className="pt-1 border-t border-neutral-700/30 text-[9px] text-neutral-400">
                              <span className="font-bold text-neutral-300">Анализ нейросети: </span>
                              {v.verdict}
                            </div>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                )
              })
            ) : (
              <div className="text-neutral-500 text-[11px] py-8 text-center">
                Нет данных о вакансиях
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}

export const DailyStatsCarousel: React.FC<DailyStatsCarouselProps> = ({
  stats,
  onVacancyLogSelect,
  onManualApply,
  totalApplied
}) => {
  const scrollRef = useRef<HTMLDivElement>(null)
  const [isMobile, setIsMobile] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.matchMedia('(max-width: 1023px)').matches : false
  )
  const [isMobileExpanded, setIsMobileExpanded] = useState(false)

  useEffect(() => {
    if (typeof window === 'undefined') return
    const mq = window.matchMedia('(max-width: 1023px)')
    const onChange = (e: MediaQueryListEvent) => setIsMobile(e.matches)
    setIsMobile(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  const handleScroll = (direction: 'left' | 'right') => {
    if (scrollRef.current) {
      const scrollAmount = isMobile && !isMobileExpanded ? 206 : 320
      scrollRef.current.scrollBy({
        left: direction === 'left' ? -scrollAmount : scrollAmount,
        behavior: 'smooth'
      })
    }
  }

  if (!stats || stats.length === 0) {
    return null
  }

  return (
    <div className="space-y-2.5 lg:space-y-3">
      {/* Header with Navigation - styled with matching height and container to right switcher */}
      <div className="w-full flex items-center justify-between bg-neutral-900 px-3 p-1 border border-neutral-850 shrink-0 h-[38px]">
        <div className="flex items-center gap-2">
          <span className="font-semibold text-white uppercase tracking-wider text-[11px]">
            Проанализировано: <span className="font-mono font-bold text-white text-xs">{totalApplied ?? stats.reduce((acc, s) => acc + (s.applied || 0), 0)}</span>
          </span>
        </div>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => handleScroll('left')}
            className="px-2.5 py-1 text-xs font-semibold rounded-none bg-neutral-800 text-neutral-300 hover:text-white hover:bg-neutral-700 transition-colors cursor-pointer"
            title="Назад"
          >
            ←
          </button>
          <button
            type="button"
            onClick={() => handleScroll('right')}
            className="px-2.5 py-1 text-xs font-semibold rounded-none bg-neutral-800 text-neutral-300 hover:text-white hover:bg-neutral-700 transition-colors cursor-pointer"
            title="Вперед"
          >
            →
          </button>
        </div>
      </div>

      {/* Swipeable / Scrollable Carousel */}
      <div
        ref={scrollRef}
        className="flex gap-2.5 overflow-x-auto pb-1 scrollbar-none select-none scroll-smooth snap-x snap-mandatory"
        style={{ scrollbarWidth: 'none', msOverflowStyle: 'none' }}
      >
        {stats.map((day, idx) => (
          <DayCard
            key={day.date}
            day={day}
            isLatest={idx === 0}
            isMobile={isMobile}
            isExpanded={!isMobile || isMobileExpanded}
            onToggleExpand={() => setIsMobileExpanded((prev) => !prev)}
            onVacancyLogSelect={onVacancyLogSelect}
            onManualApply={onManualApply}
          />
        ))}
      </div>
    </div>
  )
}
