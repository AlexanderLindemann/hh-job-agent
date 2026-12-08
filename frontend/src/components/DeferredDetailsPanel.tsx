import React, { useEffect, useRef, useState, useCallback } from 'react'
import {
  Eye,
  ExternalLink,
  Copy,
  Check,
  RefreshCw,
  Play,
  X
} from 'lucide-react'
import type { DayStat } from './DailyStatsCarousel'
import { StagesModeSwitcher } from './StagesModeSwitcher'
import { apiFetch } from '@/lib/api'

export interface DeferredItem {
  id: number
  source: string
  channel_type: 'telegram' | 'email' | 'ats' | string
  target: string
  vac_url: string
  title: string
  company: string
  score: string
  lang: string
  cover_letter: string
  status: string
  is_manual: boolean
  created_at: string
  updated_at: string
}

interface DeferredResponse {
  total: number
  counts: Record<string, number>
  manual_counts?: Record<string, number>
  manual_total?: number
  items: DeferredItem[]
}

interface DeferredDetailsPanelProps {
  isFlipped: boolean
  onBack: () => void
  onRunSingle: (stageId: string) => void
  onStatsUpdate?: (dailyStats: DayStat[], totalApplied: number) => void
  onCountChange?: (count: number) => void
  deferredCount?: number
  isDeferredRunning?: boolean
  isRunning: boolean
  currentStage: string | null
  substagesOrder?: string[]
  refreshTrigger?: number
}

function normalizeTelegramTarget(raw: string): { display: string; href: string } {
  const trimmed = (raw || '').trim()
  if (!trimmed) return { display: '—', href: '' }

  const urlMatch = trimmed.match(/(?:https?:\/\/)?(?:www\.)?(?:t\.me|telegram\.me)\/([^?\s#]+)/i)
  if (urlMatch && urlMatch[1]) {
    const clean = urlMatch[1].replace(/^@/, '').replace(/\/+$/, '')
    return {
      display: clean.includes('/') || clean.startsWith('+') ? trimmed : `@${clean}`,
      href: `https://t.me/${clean}`
    }
  }

  const tgMatch = trimmed.match(/tg:\/\/resolve\?domain=([a-zA-Z0-9_]+)/i)
  if (tgMatch && tgMatch[1]) {
    return {
      display: `@${tgMatch[1]}`,
      href: `https://t.me/${tgMatch[1]}`
    }
  }

  const cleanHandle = trimmed.replace(/^@/, '')
  if (/^[a-zA-Z0-9_]{3,64}$/.test(cleanHandle)) {
    return {
      display: `@${cleanHandle}`,
      href: `https://t.me/${cleanHandle}`
    }
  }

  return { display: trimmed, href: trimmed.startsWith('http') ? trimmed : '' }
}

function buildGmailComposeUrl(item: DeferredItem): string {
  const to = encodeURIComponent((item.target || '').trim())
  const subject = encodeURIComponent(
    item.title ? `Отклик на вакансию: ${item.title}` : 'Отклик на вакансию'
  )
  const body = item.cover_letter
    ? `&body=${encodeURIComponent(item.cover_letter.slice(0, 1400))}`
    : ''
  return `https://mail.google.com/mail/?view=cm&to=${to}&su=${subject}${body}`
}

function formatShortUrl(url: string): string {
  try {
    const parsed = new URL(url)
    const path = parsed.pathname === '/' ? '' : parsed.pathname
    return `${parsed.hostname}${path}`
  } catch {
    return url
  }
}

export const DeferredDetailsPanel: React.FC<DeferredDetailsPanelProps> = ({
  isFlipped,
  onBack,
  onRunSingle,
  onStatsUpdate,
  onCountChange,
  deferredCount,
  isDeferredRunning = false,
  isRunning,
  currentStage,
  substagesOrder,
  refreshTrigger = 0
}) => {
  const [data, setData] = useState<DeferredResponse>({
    total: 0,
    counts: { telegram: 0, email: 0, ats: 0 },
    manual_counts: { telegram: 0, email: 0, ats: 0 },
    manual_total: 0,
    items: []
  })
  const [isLoading, setIsLoading] = useState(false)
  const [showManualChecked, setShowManualChecked] = useState(true)
  const [togglingIds, setTogglingIds] = useState<Set<number>>(new Set())
  const [deletingIds, setDeletingIds] = useState<Set<number>>(new Set())
  const [runningItemId, setRunningItemId] = useState<number | null>(null)
  const [copiedKey, setCopiedKey] = useState<string | null>(null)
  const [previewItem, setPreviewItem] = useState<DeferredItem | null>(null)
  const [copiedPreview, setCopiedPreview] = useState(false)

  const dialogRef = useRef<HTMLDialogElement>(null)

  const fetchDeferredMessages = useCallback(async () => {
    setIsLoading(true)
    try {
      const res = await apiFetch('/api/deferred_messages?include_manual=true')
      if (res.ok) {
        const json: DeferredResponse = await res.json()
        setData(json)
        if (typeof json.total === 'number') {
          onCountChange?.(json.total)
        }
      }
    } catch (err) {
      console.error('Ошибка загрузки отложенных сообщений:', err)
    } finally {
      setIsLoading(false)
    }
  }, [onCountChange])

  useEffect(() => {
    if (isFlipped) {
      fetchDeferredMessages()
    }
  }, [isFlipped, refreshTrigger, fetchDeferredMessages])

  useEffect(() => {
    if (!isRunning) {
      setRunningItemId(null)
    }
  }, [isRunning])

  // Open/close native <dialog> when previewItem changes
  useEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return

    if (previewItem) {
      setCopiedPreview(false)
      if (!dialog.open) {
        dialog.showModal()
      }
    } else if (dialog.open) {
      dialog.close()
    }
  }, [previewItem])

  // Light-dismiss fallback for browsers without closedBy support (e.g., Safari / WebKit)
  useEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return

    const handleClose = () => {
      dialog.returnValue = ''
      setPreviewItem(null)
    }

    dialog.addEventListener('close', handleClose)

    if (!('closedBy' in HTMLDialogElement.prototype)) {
      const isOutside = (e: PointerEvent) => {
        const r = dialog.getBoundingClientRect()
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom
      }
      let pressedOutside = false
      const onPointerDown = (e: PointerEvent) => {
        pressedOutside = isOutside(e)
      }
      const onPointerUp = (e: PointerEvent) => {
        if (pressedOutside && isOutside(e)) {
          dialog.close()
        }
      }
      dialog.addEventListener('pointerdown', onPointerDown)
      dialog.addEventListener('pointerup', onPointerUp)
      return () => {
        dialog.removeEventListener('close', handleClose)
        dialog.removeEventListener('pointerdown', onPointerDown)
        dialog.removeEventListener('pointerup', onPointerUp)
      }
    }

    return () => {
      dialog.removeEventListener('close', handleClose)
    }
  }, [])

  const openExternalUrl = async (url: string) => {
    if (!url) return
    try {
      await apiFetch('/api/open_url', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url })
      })
    } catch {
      window.open(url, '_blank', 'noreferrer')
    }
  }

  const copyText = async (text: string, key: string) => {
    if (!text) return
    try {
      await navigator.clipboard.writeText(text)
      setCopiedKey(key)
      setTimeout(() => {
        setCopiedKey((prev) => (prev === key ? null : prev))
      }, 1400)
    } catch {
      // ignore clipboard failure
    }
  }

  const handleToggleManual = async (item: DeferredItem) => {
    if (togglingIds.has(item.id)) return
    const nextManual = !item.is_manual

    setTogglingIds((prev) => new Set(prev).add(item.id))
    setData((prev) => {
      const ch = item.channel_type
      const updatedItems = prev.items.map((it) =>
        it.id === item.id
          ? { ...it, is_manual: nextManual, status: nextManual ? 'manual' : 'pending' }
          : it
      )
      const delta = nextManual ? -1 : 1
      const nextChannelCount = Math.max(0, (prev.counts[ch] || 0) + delta)
      const nextCounts = { ...prev.counts, [ch]: nextChannelCount }
      const nextTotal = Object.values(nextCounts).reduce((a, b) => a + b, 0)
      return {
        ...prev,
        counts: nextCounts,
        total: nextTotal,
        items: updatedItems
      }
    })

    try {
      const res = await apiFetch(`/api/deferred_messages/${item.id}/manual`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_manual: nextManual })
      })
      if (res.ok) {
        const json = await res.json()
        setData((prev) => ({
          ...prev,
          counts: json.counts || prev.counts,
          total: typeof json.total === 'number' ? json.total : prev.total,
          manual_counts: json.manual_counts || prev.manual_counts,
          manual_total: typeof json.manual_total === 'number' ? json.manual_total : prev.manual_total,
          items: prev.items.map((it) => (it.id === item.id && json.item ? json.item : it))
        }))
        if (typeof json.total === 'number') {
          onCountChange?.(json.total)
        }
        if (onStatsUpdate && json.daily_stats) {
          onStatsUpdate(json.daily_stats, json.total_applied)
        }
      } else {
        await fetchDeferredMessages()
      }
    } catch {
      await fetchDeferredMessages()
    } finally {
      setTogglingIds((prev) => {
        const next = new Set(prev)
        next.delete(item.id)
        return next
      })
    }
  }

  const handleRunSingleItem = async (item: DeferredItem) => {
    if (isRunning || runningItemId !== null) return
    setRunningItemId(item.id)
    try {
      const res = await apiFetch(`/api/deferred_messages/${item.id}/run`, {
        method: 'POST'
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        setRunningItemId(null)
        alert(`Не удалось запустить отклик: ${err.detail || res.statusText || 'Ошибка сервера'}`)
      }
    } catch (err) {
      setRunningItemId(null)
      alert(`Ошибка запуска: сервер недоступен (${err})`)
    }
  }

  const handleDeleteItem = async (item: DeferredItem) => {
    if (deletingIds.has(item.id)) return
    setDeletingIds((prev) => new Set(prev).add(item.id))
    setData((prev) => {
      const ch = item.channel_type
      const wasPending = !item.is_manual
      const nextChannelCount = wasPending ? Math.max(0, (prev.counts[ch] || 0) - 1) : (prev.counts[ch] || 0)
      const nextCounts = { ...prev.counts, [ch]: nextChannelCount }
      const nextTotal = Object.values(nextCounts).reduce((a, b) => a + b, 0)
      return {
        ...prev,
        counts: nextCounts,
        total: nextTotal,
        items: prev.items.filter((it) => it.id !== item.id)
      }
    })

    try {
      const res = await apiFetch(`/api/deferred_messages/${item.id}`, {
        method: 'DELETE'
      })
      if (res.ok) {
        const json = await res.json()
        setData((prev) => ({
          ...prev,
          counts: json.counts || prev.counts,
          total: typeof json.total === 'number' ? json.total : prev.total,
          manual_counts: json.manual_counts || prev.manual_counts,
          manual_total: typeof json.manual_total === 'number' ? json.manual_total : prev.manual_total
        }))
        if (typeof json.total === 'number') {
          onCountChange?.(json.total)
        }
      } else {
        await fetchDeferredMessages()
      }
    } catch {
      await fetchDeferredMessages()
    } finally {
      setDeletingIds((prev) => {
        const next = new Set(prev)
        next.delete(item.id)
        return next
      })
    }
  }

  const orderedChannels = (() => {
    const base = substagesOrder && substagesOrder.length > 0 ? substagesOrder : ['telegram', 'email', 'ats']
    const normalized = base.map((c) => (c === 'gmail' ? 'email' : c.replace(/^deferred_/, '')))
    const unique: string[] = []
    for (const c of [...normalized, 'telegram', 'email', 'ats']) {
      if (['telegram', 'email', 'ats'].includes(c) && !unique.includes(c)) {
        unique.push(c)
      }
    }
    return unique
  })()

  const channelMeta: Record<
    string,
    {
      title: string
      stageId: string
      emptyText: string
    }
  > = {
    telegram: {
      title: 'Отправка в Telegram',
      stageId: 'deferred_telegram',
      emptyText: 'Нет отложенных контактов в Telegram'
    },
    email: {
      title: 'Отправка в Gmail',
      stageId: 'deferred_email',
      emptyText: 'Нет отложенных писем в Gmail'
    },
    ats: {
      title: 'Сторонние сайты (ATS)',
      stageId: 'deferred_ats',
      emptyText: 'Нет сторонних сайтов в очереди'
    }
  }

  const totalPending = deferredCount ?? (data.total || 0)
  const totalManual = data.items.filter((i) => i.is_manual).length

  return (
    <div className="w-full h-full flex flex-col bg-white text-neutral-950 border border-neutral-300 rounded-none overflow-hidden select-none">
      {/* Top White Header with Mode Switcher */}
      <div className="flex items-center justify-between gap-2 px-3 py-2 bg-neutral-100 border-b border-neutral-200 shrink-0 flex-wrap">
        <StagesModeSwitcher
          activeMode="deferred"
          theme="light"
          deferredCount={totalPending}
          isDeferredRunning={isDeferredRunning}
          onSelectStages={onBack}
          onSelectDeferred={() => {}}
        />

        <div className="flex items-center gap-1.5 shrink-0 ml-auto">
          {totalManual > 0 && (
            <button
              type="button"
              onClick={() => setShowManualChecked((v) => !v)}
              className={`px-2 py-1 text-[10px] font-mono border rounded-none transition-colors cursor-pointer ${
                showManualChecked
                  ? 'bg-white border-neutral-300 text-neutral-700 hover:bg-neutral-200'
                  : 'bg-neutral-900 border-neutral-900 text-white'
              }`}
              title={showManualChecked ? 'Скрыть отмеченные вручную' : 'Показать отмеченные вручную'}
            >
              {showManualChecked ? `Галочки (${totalManual})` : `Скрыто (${totalManual})`}
            </button>
          )}

          <button
            type="button"
            onClick={fetchDeferredMessages}
            disabled={isLoading}
            className="p-1.5 bg-neutral-200 hover:bg-neutral-300 text-neutral-800 rounded-none transition-colors cursor-pointer disabled:opacity-40"
            title="Обновить список"
            aria-label="Обновить список отложенных сообщений"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoading ? 'animate-spin' : ''}`} />
          </button>

          <button
            type="button"
            disabled={isRunning || totalPending === 0}
            onClick={() => onRunSingle('deferred')}
            className="px-2.5 py-1 text-[11px] font-bold uppercase tracking-wider bg-neutral-950 hover:bg-neutral-800 text-white rounded-none transition-colors cursor-pointer disabled:opacity-30 disabled:cursor-not-allowed flex items-center gap-1.5"
            title="Запустить отправку всех ожидающих откликов с помощью нейросети"
          >
            <Play className="w-3 h-3 fill-current" />
            <span>Запустить ИИ</span>
          </button>
        </div>
      </div>

      {/* Scrollable Sections by Substage */}
      <div className="flex-1 min-h-0 overflow-y-auto scroll-light p-3.5 space-y-5">
        {orderedChannels.map((ch) => {
          const meta = channelMeta[ch]
          if (!meta) return null

          const allChannelItems = data.items.filter((it) => it.channel_type === ch)
          const visibleItems = showManualChecked
            ? allChannelItems
            : allChannelItems.filter((it) => !it.is_manual)

          const pendingCount = data.counts[ch] ?? allChannelItems.filter((it) => !it.is_manual).length
          const isChannelRunning = currentStage === meta.stageId || currentStage === 'deferred'

          return (
            <section
              key={ch}
              className="space-y-1.5"
              aria-label={meta.title}
            >
              {/* Clean Accent Text Header (No Box Fill, No Substage Icons) */}
              <div className="flex items-center justify-between gap-2 pb-1.5 border-b border-neutral-950">
                <div className="flex items-baseline gap-2 min-w-0">
                  <h2 className="text-[11px] font-extrabold uppercase tracking-wider text-neutral-950 truncate">
                    {meta.title}
                  </h2>
                  <span className="font-mono text-[11px] font-bold text-neutral-500 shrink-0">
                    {pendingCount}
                  </span>
                  {isChannelRunning && (
                    <span className="w-1.5 h-1.5 rounded-full bg-neutral-950 animate-pulse shrink-0 self-center" />
                  )}
                </div>

                <button
                  type="button"
                  disabled={isRunning || pendingCount === 0}
                  onClick={() => onRunSingle(meta.stageId)}
                  className="px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider bg-neutral-950 hover:bg-neutral-800 text-white rounded-none transition-colors cursor-pointer disabled:opacity-25 disabled:cursor-not-allowed flex items-center gap-1 shrink-0"
                  title={`Запустить только "${meta.title}" через нейросеть`}
                >
                  <Play className="w-2.5 h-2.5 fill-current" />
                  <span>ИИ</span>
                </button>
              </div>

              {/* Section Items */}
              {visibleItems.length === 0 ? (
                <div className="py-2 text-[11px] font-mono text-neutral-400">
                  {meta.emptyText}
                </div>
              ) : (
                <div className="divide-y divide-neutral-200">
                  {visibleItems.map((item) => {
                    const isChecked = item.is_manual
                    const isBusy = togglingIds.has(item.id) || deletingIds.has(item.id)
                    const isThisItemRunning = isRunning && runningItemId === item.id
                    const tgInfo = ch === 'telegram' ? normalizeTelegramTarget(item.target) : null
                    const hasCoverLetter = Boolean(item.cover_letter && item.cover_letter.trim().length > 0)

                    return (
                      <div
                        key={item.id}
                        className={`py-2 flex items-start justify-between gap-2 transition-colors ${
                          isChecked ? 'opacity-65' : ''
                        }`}
                      >
                        {/* Left Details */}
                        <div className="flex-1 min-w-0 space-y-0.5">
                          {/* Title + Company + Score */}
                          <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
                            {item.vac_url ? (
                              <button
                                type="button"
                                onClick={() => openExternalUrl(item.vac_url)}
                                className={`text-xs font-semibold text-left truncate max-w-full hover:underline cursor-pointer ${
                                  isChecked ? 'line-through text-neutral-500' : 'text-neutral-950'
                                }`}
                                title={`Открыть вакансию: ${item.vac_url}`}
                              >
                                {item.title || 'Вакансия'}
                              </button>
                            ) : (
                              <span
                                className={`text-xs font-semibold truncate ${
                                  isChecked ? 'line-through text-neutral-500' : 'text-neutral-950'
                                }`}
                              >
                                {item.title || 'Вакансия'}
                              </span>
                            )}

                            {item.company && item.company !== 'Company hidden' && (
                              <span className="text-[11px] text-neutral-500 truncate">
                                · {item.company}
                              </span>
                            )}

                            {item.score && Number(item.score) > 0 && (
                              <span className="text-[10px] font-mono font-bold text-neutral-600 shrink-0">
                                {item.score}/10
                              </span>
                            )}

                            {item.source && (
                              <span className="text-[9px] font-mono uppercase text-neutral-400 shrink-0">
                                {item.source}
                              </span>
                            )}
                          </div>

                          {/* Target Link / Login / URL */}
                          <div className="flex items-center gap-1.5 min-w-0">
                            {ch === 'telegram' && tgInfo && (
                              <>
                                {tgInfo.href ? (
                                  <button
                                    type="button"
                                    onClick={() => openExternalUrl(tgInfo.href)}
                                    className="inline-flex items-center gap-1 text-[11px] font-mono font-bold text-neutral-950 hover:underline cursor-pointer truncate"
                                    title={`Открыть ${tgInfo.href}`}
                                  >
                                    <span className="truncate">{tgInfo.display}</span>
                                    <ExternalLink className="w-2.5 h-2.5 text-neutral-500 shrink-0" />
                                  </button>
                                ) : (
                                  <span className="text-[11px] font-mono font-bold text-neutral-950 truncate">
                                    {tgInfo.display}
                                  </span>
                                )}
                                <button
                                  type="button"
                                  onClick={() => copyText(tgInfo.display, `tg-${item.id}`)}
                                  className="p-0.5 text-neutral-400 hover:text-neutral-950 cursor-pointer shrink-0"
                                  title="Скопировать логин"
                                  aria-label={`Скопировать логин ${tgInfo.display}`}
                                >
                                  {copiedKey === `tg-${item.id}` ? (
                                    <Check className="w-3 h-3 text-neutral-950" />
                                  ) : (
                                    <Copy className="w-3 h-3" />
                                  )}
                                </button>
                              </>
                            )}

                            {ch === 'email' && (
                              <>
                                <button
                                  type="button"
                                  onClick={() => openExternalUrl(buildGmailComposeUrl(item))}
                                  className="inline-flex items-center gap-1 text-[11px] font-mono font-semibold text-neutral-950 hover:underline cursor-pointer truncate"
                                  title={`Открыть черновик в Gmail для ${item.target}`}
                                >
                                  <span className="truncate">{item.target}</span>
                                  <ExternalLink className="w-2.5 h-2.5 text-neutral-500 shrink-0" />
                                </button>
                                <button
                                  type="button"
                                  onClick={() => copyText(item.target, `em-${item.id}`)}
                                  className="p-0.5 text-neutral-400 hover:text-neutral-950 cursor-pointer shrink-0"
                                  title="Скопировать email"
                                  aria-label={`Скопировать email ${item.target}`}
                                >
                                  {copiedKey === `em-${item.id}` ? (
                                    <Check className="w-3 h-3 text-neutral-950" />
                                  ) : (
                                    <Copy className="w-3 h-3" />
                                  )}
                                </button>
                              </>
                            )}

                            {ch === 'ats' && (
                              <>
                                <button
                                  type="button"
                                  onClick={() => openExternalUrl(item.target)}
                                  className="inline-flex items-center gap-1 text-[11px] font-mono text-neutral-700 hover:text-neutral-950 hover:underline cursor-pointer truncate max-w-full"
                                  title={`Перейти на сайт для ручного заполнения: ${item.target}`}
                                >
                                  <span className="truncate">{formatShortUrl(item.target)}</span>
                                  <ExternalLink className="w-2.5 h-2.5 text-neutral-500 shrink-0" />
                                </button>
                                <button
                                  type="button"
                                  onClick={() => copyText(item.target, `ats-${item.id}`)}
                                  className="p-0.5 text-neutral-400 hover:text-neutral-950 cursor-pointer shrink-0"
                                  title="Скопировать ссылку"
                                  aria-label={`Скопировать ссылку ${item.target}`}
                                >
                                  {copiedKey === `ats-${item.id}` ? (
                                    <Check className="w-3 h-3 text-neutral-950" />
                                  ) : (
                                    <Copy className="w-3 h-3" />
                                  )}
                                </button>
                              </>
                            )}
                          </div>
                        </div>

                        {/* Right Actions: Preview + Per-ATS Play + Concise "Обработано" + Remove (X) */}
                        <div className="flex items-center gap-1 shrink-0 pt-0.5">
                          <button
                            type="button"
                            onClick={() => setPreviewItem(item)}
                            className={`px-1.5 py-1 text-[10px] font-mono border rounded-none transition-colors cursor-pointer flex items-center gap-1 ${
                              hasCoverLetter
                                ? 'bg-white border-neutral-300 text-neutral-800 hover:border-neutral-950'
                                : 'bg-white border-neutral-200 text-neutral-400 hover:text-neutral-700'
                            }`}
                            title={
                              hasCoverLetter
                                ? 'Посмотреть подготовленное сообщение'
                                : 'Подготовленное сообщение отсутствует'
                            }
                          >
                            <Eye className="w-3 h-3 shrink-0" />
                            <span>{ch === 'email' ? 'Письмо' : 'Текст'}</span>
                          </button>

                          {ch === 'ats' && !isChecked && (
                            <button
                              type="button"
                              disabled={isRunning}
                              onClick={() => handleRunSingleItem(item)}
                              className={`px-2 py-1 text-[10px] font-mono rounded-none transition-colors flex items-center justify-center cursor-pointer disabled:opacity-30 disabled:cursor-not-allowed ${
                                isThisItemRunning
                                  ? 'bg-neutral-950 text-white animate-pulse'
                                  : 'bg-neutral-950 hover:bg-neutral-800 text-white'
                              }`}
                              title="Запустить отправку резюме на этом сайте нашими инструментами"
                              aria-label={`Запустить автоотклик для ${item.title || item.target}`}
                            >
                              <Play className="w-3 h-3 fill-current" />
                            </button>
                          )}

                          <label
                            className={`inline-flex items-center gap-1.5 px-2 py-1 text-[10px] font-mono border rounded-none transition-colors cursor-pointer select-none ${
                              isChecked
                                ? 'bg-neutral-950 border-neutral-950 text-white font-bold'
                                : 'bg-white border-neutral-300 hover:border-neutral-950 text-neutral-900 font-medium'
                            } ${isBusy ? 'opacity-50 pointer-events-none' : ''}`}
                            title={
                              isChecked
                                ? 'Засчитано как ручной отклик (нажмите, чтобы снять отметку)'
                                : 'Отметить как обработанное вручную и засчитать в карточку отзывов'
                            }
                          >
                            <input
                              type="checkbox"
                              checked={isChecked}
                              disabled={isBusy}
                              onChange={() => handleToggleManual(item)}
                              className="deferred-manual-checkbox"
                              aria-label={`Обработано: ${item.title || item.target}`}
                            />
                            <span>Обработано</span>
                          </label>

                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() => handleDeleteItem(item)}
                            className="p-1 text-neutral-400 hover:text-neutral-950 hover:bg-neutral-100 rounded-none transition-colors cursor-pointer disabled:opacity-30"
                            title="Удалить ссылку из очереди (невалидна или устарела)"
                            aria-label={`Удалить ${item.title || item.target} из очереди`}
                          >
                            <X className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </section>
          )
        })}
      </div>

      {/* Native Modal <dialog> for Viewing Prepared Cover Letter */}
      <dialog
        ref={dialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-labelledby="deferred-preview-title"
        className="w-[min(560px,92vw)] max-h-[82vh] p-0 bg-white text-neutral-950 border border-neutral-900 shadow-2xl rounded-none m-auto open:flex flex-col overflow-hidden"
      >
        {previewItem && (
          <>
            <div className="flex items-start justify-between gap-3 px-4 py-3 bg-neutral-100 border-b border-neutral-200 shrink-0">
              <div className="min-w-0 space-y-0.5">
                <div className="flex items-center gap-2">
                  <span className="px-1.5 py-0.5 text-[10px] font-mono font-bold uppercase bg-neutral-950 text-white">
                    {previewItem.channel_type === 'email'
                      ? 'Gmail'
                      : previewItem.channel_type === 'telegram'
                      ? 'Telegram'
                      : 'ATS'}
                  </span>
                  {previewItem.score && Number(previewItem.score) > 0 && (
                    <span className="text-[11px] font-mono font-bold text-neutral-600">
                      Оценка: {previewItem.score}/10
                    </span>
                  )}
                </div>
                <h1 id="deferred-preview-title" className="text-sm font-bold text-neutral-950 break-words">
                  {previewItem.title || 'Подготовленное сообщение'}
                </h1>
                <div className="text-xs font-mono text-neutral-600 break-all">
                  {previewItem.company && previewItem.company !== 'Company hidden'
                    ? `${previewItem.company} · `
                    : ''}
                  {previewItem.target}
                </div>
              </div>

              <button
                type="button"
                onClick={() => dialogRef.current?.close()}
                className="px-2 py-1 text-xs font-mono font-bold bg-neutral-200 hover:bg-neutral-300 text-neutral-900 rounded-none cursor-pointer shrink-0"
                aria-label="Закрыть окно просмотра"
              >
                ✕
              </button>
            </div>

            <div className="flex-1 min-h-0 overflow-y-auto scroll-light p-4 space-y-3">
              {previewItem.channel_type === 'email' && (
                <div className="text-xs font-mono bg-neutral-50 border border-neutral-200 px-3 py-2 space-y-1">
                  <div>
                    <span className="text-neutral-500">Кому: </span>
                    <span className="font-semibold text-neutral-900 select-all">{previewItem.target}</span>
                  </div>
                  <div>
                    <span className="text-neutral-500">Тема: </span>
                    <span className="text-neutral-900 select-all">
                      {previewItem.title ? `Отклик на вакансию: ${previewItem.title}` : 'Отклик на вакансию'}
                    </span>
                  </div>
                </div>
              )}

              <div>
                <div className="text-[10px] font-mono uppercase tracking-wider text-neutral-500 mb-1.5">
                  Подготовленный текст сообщения
                </div>
                {previewItem.cover_letter && previewItem.cover_letter.trim().length > 0 ? (
                  <div className="p-3 bg-neutral-50 border border-neutral-200 text-xs leading-relaxed text-neutral-900 whitespace-pre-wrap select-text font-sans">
                    {previewItem.cover_letter}
                  </div>
                ) : (
                  <div className="p-3 bg-neutral-50 border border-dashed border-neutral-300 text-xs text-neutral-500 font-mono">
                    Текст сообщения еще не подготовлен (для коротких анонсов письмо генерируется нейросетью при переходе на страницу вакансии).
                  </div>
                )}
              </div>
            </div>

            <div className="flex items-center justify-between gap-2 px-4 py-3 bg-neutral-100 border-t border-neutral-200 shrink-0">
              <div className="flex items-center gap-2">
                {previewItem.cover_letter && previewItem.cover_letter.trim().length > 0 && (
                  <button
                    type="button"
                    onClick={async () => {
                      await copyText(previewItem.cover_letter, 'modal-preview')
                      setCopiedPreview(true)
                      setTimeout(() => setCopiedPreview(false), 1500)
                    }}
                    className="px-3 py-1.5 text-xs font-bold bg-neutral-950 hover:bg-neutral-800 text-white rounded-none cursor-pointer flex items-center gap-1.5"
                  >
                    {copiedPreview ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                    <span>{copiedPreview ? 'Скопировано' : 'Копировать текст'}</span>
                  </button>
                )}

                {previewItem.channel_type === 'email' && (
                  <button
                    type="button"
                    onClick={() => openExternalUrl(buildGmailComposeUrl(previewItem))}
                    className="px-3 py-1.5 text-xs font-semibold bg-white hover:bg-neutral-200 text-neutral-900 border border-neutral-300 rounded-none cursor-pointer flex items-center gap-1.5"
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                    <span>Открыть в Gmail</span>
                  </button>
                )}

                {previewItem.channel_type === 'telegram' && (
                  <button
                    type="button"
                    onClick={() => {
                      const info = normalizeTelegramTarget(previewItem.target)
                      if (info.href) openExternalUrl(info.href)
                    }}
                    className="px-3 py-1.5 text-xs font-semibold bg-white hover:bg-neutral-200 text-neutral-900 border border-neutral-300 rounded-none cursor-pointer flex items-center gap-1.5"
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                    <span>Открыть Telegram</span>
                  </button>
                )}

                {previewItem.channel_type === 'ats' && (
                  <button
                    type="button"
                    onClick={() => openExternalUrl(previewItem.target)}
                    className="px-3 py-1.5 text-xs font-semibold bg-white hover:bg-neutral-200 text-neutral-900 border border-neutral-300 rounded-none cursor-pointer flex items-center gap-1.5"
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                    <span>Открыть сайт</span>
                  </button>
                )}
              </div>

              <button
                type="button"
                autoFocus
                onClick={() => dialogRef.current?.close()}
                className="px-3 py-1.5 text-xs font-semibold bg-neutral-200 hover:bg-neutral-300 text-neutral-900 rounded-none cursor-pointer"
              >
                Закрыть
              </button>
            </div>
          </>
        )}
      </dialog>
    </div>
  )
}
