import React, { useEffect, useLayoutEffect, useRef, useState, useMemo, useCallback } from 'react'
import { Copy, Trash2, Check, CornerDownLeft, ArrowDown, ArrowDownToLine, Search, X } from 'lucide-react'

export interface LogEntry {
  type: string
  text: string
  stage?: string | null
  level: string
  timestamp: string
}

export interface StageInfo {
  id: string
  name: string
  platform?: string
}

interface LiveTerminalProps {
  logs: LogEntry[]
  stages?: StageInfo[]
  onClear: () => void
  isRunning?: boolean
  currentStage?: string | null
  className?: string
  onSendInput?: (input: string) => void
}

// Fallback stage numbering for default stages
const KNOWN_STAGE_NUMBERS: Record<string, number> = {
  retry_failed: 1,
  'повтор неуспешных откликов': 1,
  'smart retry': 1,
  hh_chats: 2,
  'чаты headhunter': 2,
  'чаты headhunter (hh.ru)': 2,
  hh: 3,
  headhunter: 3,
  'hh.ru': 3,
  'headhunter (hh.ru)': 3,
  habr: 4,
  'habr career': 4,
  'хабр карьера': 4,
  getmatch: 5,
  hirify: 6,
  'hirify.me': 6,
  telegram: 7,
  'telegram каналы': 7,
  gmail: 8,
  'gmail inbox': 8,
  linkedin: 9,
  'linkedin (easy apply & ats)': 9,
}

// Determines the 1-based stage number
function resolveStageNumber(
  stageStr?: string | null,
  text?: string,
  stages?: StageInfo[]
): number | null {
  if (stageStr) {
    const s = stageStr.trim().toLowerCase()
    // Deferred and custom URL stages do not belong to numbered pipeline stages 1..9
    if (s.startsWith('deferred') || s.startsWith('custom_url')) {
      return null
    }
    // Already numeric
    const asNum = parseInt(s, 10)
    if (!isNaN(asNum) && String(asNum) === s) {
      return asNum
    }
    // Search in current stages list
    if (stages && stages.length > 0) {
      const idx = stages.findIndex(
        (st) =>
          st.id.toLowerCase() === s ||
          st.name.toLowerCase() === s ||
          (st.platform && st.platform.toLowerCase() === s)
      )
      if (idx !== -1) return idx + 1
    }
    // Search in known stage map
    if (KNOWN_STAGE_NUMBERS[s] !== undefined) {
      return KNOWN_STAGE_NUMBERS[s]
    }
  }

  // Deduce stage from platform names in text if stage is empty/unspecified
  if (text) {
    const t = text.toLowerCase()
    if (t.includes('hh.ru') || t.includes('headhunter') || t.includes('[hh]')) {
      if (t.includes('чат') || t.includes('диалог') || t.includes('сообщени')) {
        return 2
      }
      return 3
    }
    if (t.includes('habr') || t.includes('хабр')) return 4
    if (t.includes('getmatch')) return 5
    if (t.includes('hirify')) return 6
    if (t.includes('telegram') || t.includes('телеграм')) return 7
    if (t.includes('gmail')) return 8
    if (t.includes('linkedin')) return 9
    if (t.includes('smart retry') || t.includes('повтор неуспешных') || t.includes('этап повтора')) return 1
  }

  return null
}

// Check if a line is solely a separator (dashes, equals, etc.)
function isSeparatorLine(text: string): boolean {
  if (!text) return true
  const trimmed = text.trim()
  if (trimmed.length < 3) return false
  return /^[-=_~*─—]{3,}$/.test(trimmed)
}

// Formats chat follow-up reminder notices into concise single line: "Company: отправлено DD.MM.YYYY — напоминать рано"
function formatFollowupNotice(text: string): string {
  const m = text.match(/\[(.*?)\s*\|.*?\]\s*Отклик отправлен\s*(\d+)\s*дн\.\s*назад.*?Следующая проверка:\s*([0-9]{2}\.[0-9]{2}\.[0-9]{4})/i)
  if (m) {
    const company = m[1].trim()
    const parts = m[3].split('.')
    const d = new Date(parseInt(parts[2]), parseInt(parts[1]) - 1, parseInt(parts[0]))
    d.setDate(d.getDate() - 7)
    const dateStr = `${String(d.getDate()).padStart(2, '0')}.${String(d.getMonth() + 1).padStart(2, '0')}.${d.getFullYear()}`
    return `${company}: отправлено ${dateStr} — напоминать рано`
  }
  return text
}

// Strips ALL emojis, pictographs, dingbats, and redundant bracketed platform names
function cleanLogText(text: string): string {
  if (!text) return ''
  let cleaned = text

  // 1. Remove all emojis, pictographs, dingbats, and decorative symbols
  cleaned = cleaned
    .replace(/\p{Extended_Pictographic}/gu, '')
    .replace(/[\u{1F1E6}-\u{1F1FF}\u{FE00}-\u{FE0F}\u{200D}\u{2600}-\u{27BF}\u{2B50}\u{2B55}\u{2934}\u{2935}\u{2139}\u{3030}\u{25AA}-\u{25FE}]/gu, '')

  // 2. Format follow-up notice if present
  cleaned = formatFollowupNotice(cleaned)

  // 3. Handle [Platform | 'query'] patterns -> ['query']
  cleaned = cleaned.replace(
    /\[(hh\.ru|hh|headhunter|habr\s*career|habr|хабр|getmatch|hirify\.me|hirify|telegram|телеграм|gmail|linkedin)\s*\|\s*([^\]]+)\]/gi,
    '[$2]'
  )

  // 4. Remove standalone [Platform] brackets
  cleaned = cleaned.replace(
    /\[(hh\.ru|hh|headhunter|habr\s*career|habr|хабр|getmatch|hirify\.me|hirify|telegram|телеграм|gmail|linkedin|smart\s*retry)\]\s*/gi,
    ''
  )

  // 5. Remove any raw file log timestamps or level prefixes: [YYYY-MM-DD HH:MM:SS] [hh] [INFO]
  cleaned = cleaned.replace(/^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\]\s*(?:\[[^\]]+\]\s*)*(?:\[(INFO|WARNING|ERROR|SUCCESS)\]\s*)?/i, '')

  // 6. Clean redundant trailing verdict in [ЛОГ] lines: [ЛОГ] ... -> ПРОПУЩЕНО (не Java) (long text...)
  if (cleaned.startsWith('[ЛОГ') || cleaned.includes('[ЛОГ]')) {
    cleaned = cleaned.replace(/\s*\([^)]*(?:ваканси|требует|опыт|стек|навык|резюме|соискател|кандидат|разработ)[^)]*\)$/i, '')
  }

  // 7. Clean up leftover double spaces and leading spaces
  cleaned = cleaned.replace(/^[ \t]+/, '').replace(/[ \t]{2,}/g, ' ')

  return cleaned
}

// Determines the correct descriptive neural module name based on context and task
function getLlmModuleName(rawText: string, _stageNum: number | null, stageStr?: string | null): string {
  const t = rawText.toLowerCase()
  const s = (stageStr || '').toLowerCase()
  const taskMatch = rawText.match(/task=([^\s]+)/i)
  const task = (taskMatch ? taskMatch[1] : '').toLowerCase()

  // 1. Explicit task= mappings (always evaluated BEFORE any text/stage fallbacks)
  if (task === 'vacancy_market_classification') {
    return '[Классификатор рынка]'
  }
  if (task === 'vacancy_matching' || task === 'analyze_vacancy') {
    return '[Модуль соответствия]'
  }
  if (task === 'universal_react_step') {
    return '[Веб-агент форм]'
  }
  if (
    task === 'ats_page_analysis' ||
    task === 'modal_action_analysis' ||
    task === 'web_next_step_analysis' ||
    task === 'ats_failure_diagnosis' ||
    task === 'select_modal_button' ||
    task === 'select_job_apply_button' ||
    task === 'linkedin_expand_description'
  ) {
    return '[Веб-навигация]'
  }
  if (task === 'ats_playbook_distill') {
    return '[Память сайтов]'
  }
  if (task === 'form_semantic_audit') {
    return '[Аудит формы]'
  }
  if (task === 'stuck_agent_vision_advice') {
    return '[Визуальный помощник]'
  }
  if (task === 'verify_page_blocked_vision' || task === 'solve_captcha_ocr') {
    return '[Модуль капчи]'
  }
  if (task === 'auth_state_verification') {
    return '[Проверка входа]'
  }
  if (task === 'error_incident_clustering') {
    return '[Анализ ошибок]'
  }
  if (task === 'telegram_batch_triage') {
    return '[Модуль Telegram]'
  }
  if (task === 'hh_chat_analysis') {
    return '[Анализ диалога]'
  }
  if (task === 'hh_chat_option_match') {
    return '[Подбор кнопки ответа]'
  }
  if (task === 'analyze_tg_chat') {
    return '[Анализ чата Telegram]'
  }
  if (task === 'generate_followup_reminder') {
    return '[Модуль напоминаний]'
  }
  if (task === 'auto_learn_qa') {
    return '[База знаний Q&A]'
  }
  if (task.startsWith('answer_screening') || task === 'pick_checkbox_options') {
    return '[Модуль опросов]'
  }
  if (task.includes('cover_letter')) {
    return '[Модуль письма]'
  }
  if (task === 'extract_contacts') {
    return '[Модуль контактов]'
  }
  if (task === 'visual_proof_audit' || task === 'form_visual_audit' || task === 'overlay_vision_audit' || task === 'microbatch_vision_check' || task === 'hh_unread_filter_vision_check') {
    return '[Визуальный аудит]'
  }
  if (task.includes('text_proof') || task.includes('proof_audit')) {
    return '[Веб-аудит]'
  }

  // 2. Fallback matching by spaced Russian task names / text / stage context
  if (t.includes('оценка соответствия')) {
    return '[Модуль соответствия]'
  }
  if (
    t.includes('маппинг полей') ||
    t.includes('поиск кнопки') ||
    t.includes('нейровыбор') ||
    t.includes('выбор резюме')
  ) {
    return '[Веб-навигация]'
  }
  if (t.includes('истории переписки')) {
    return '[Анализ переписки Email]'
  }
  if (t.includes('напоминан')) {
    return '[Модуль напоминаний]'
  }
  if (t.includes('опрос') || t.includes('скрининг')) {
    return '[Модуль опросов]'
  }
  if (t.includes('письм')) {
    return '[Модуль письма]'
  }
  if (t.includes('контакт') || t.includes('contact')) {
    return '[Модуль контактов]'
  }
  if (task.includes('vision') || t.includes('type=vision') || t.includes('vl-7b') || t.includes('аудит экрана')) {
    return '[Визуальный аудит]'
  }
  if (t.includes('чат') || s.includes('chat')) {
    return '[Модуль диалогов]'
  }
  return '[Нейросеть]'
}

// Semantic level detection (guarantees error/warning logs get proper coloring)
function getEffectiveLevel(log: LogEntry): 'error' | 'warning' | 'success' | 'stage_start' | 'info' {
  const t = (log?.text || '').toLowerCase()

  // Follow-up notices are calm neutral info, never bright green
  if (t.includes('напоминать рано') || t.includes('напоминание рано')) {
    return 'info'
  }

  if (log.level === 'error' || log.level === 'warning' || log.level === 'success' || log.level === 'stage_start') {
    // If backend marked "напоминать рано" as success, override to info:
    if (log.level === 'success' && (t.includes('напоминать рано') || t.includes('напоминание рано'))) {
      return 'info'
    }
    return log.level
  }
  if (t.startsWith('[fail]') || t.includes('не подтверждено')) {
    return 'error'
  }
  if (t.startsWith('[ok]') || t.includes(': подтверждено')) {
    return 'success'
  }
  if (t.includes('❌') || t.includes('ошибка') || t.includes('error') || t.includes('exception') || t.includes('failed')) {
    return 'error'
  }
  if (t.includes('⚠️') || t.includes('внимание') || t.includes('warning')) {
    return 'warning'
  }
  if (t.includes('✅') || t.includes('успешно') || t.includes('success')) {
    return 'success'
  }
  if (t.startsWith('▶️') || t.includes('начало этапа') || t.startsWith('этап ') || t.startsWith('этап:')) {
    return 'stage_start'
  }
  return 'info'
}

// Serious, calm, mature colors for timestamps corresponding to filter / level
function getTimestampColor(level: 'error' | 'warning' | 'success' | 'stage_start' | 'info'): string {
  switch (level) {
    case 'error':
      return 'text-[#cf6671]'
    case 'warning':
      return 'text-[#c98e63]'
    case 'success':
      return 'text-[#6bb587]'
    case 'stage_start':
      return 'text-[#7ea2d6]'
    default:
      return 'text-neutral-500'
  }
}

// Mature styling for log line container and text
function getLogClass(level: 'error' | 'warning' | 'success' | 'stage_start' | 'info', text: string = ''): string {
  if (text.startsWith('> ') || text.startsWith('❯ ')) {
    return 'text-[#86e2ab] font-medium bg-neutral-950/70 border-l-2 border-[#225739]'
  }
  // Vacancy line: bold font to cleanly separate jobs without horizontal dash lines
  if (text.startsWith('Вакансия:') || text.match(/^\[\d+\]\s*Вакансия:/i) || text.includes('Вакансия:')) {
    return 'font-bold text-white bg-neutral-900/60 px-1 py-1 mt-1 border-l-2 border-neutral-600'
  }
  // Stage header: bold distinctive styling
  if (text.startsWith('ЭТАП') || text.startsWith('Этап') || level === 'stage_start' || text.startsWith('Начало этапа:')) {
    return 'font-bold text-neutral-100 bg-neutral-850 px-1.5 py-1 mt-2 border-l-2 border-neutral-400'
  }
  switch (level) {
    case 'error':
      return 'bg-[#240d10]/40 border-l-2 border-[#7a222c] text-[#f5a3ab]'
    case 'warning':
      return 'bg-[#1d140e]/40 border-l-2 border-[#613c23] text-[#deb494]'
    case 'success':
      return 'bg-[#0b1d14]/40 border-l-2 border-[#1c4d30] text-[#96d8af]'
    default:
      return 'text-neutral-300'
  }
}

// Parsed evaluation log data
interface EvaluationInfo {
  isEvaluation: boolean
  scoreText: string
  verdictPreview: string
  fullVerdict: string
}

function parseEvaluationLog(cleanText: string): EvaluationInfo {
  const lower = cleanText.toLowerCase()
  // Do not treat skip notices or comparisons as evaluation cards
  if (lower.includes('пропуск') || lower.includes('пропускаем') || lower.includes('ниже порога') || lower.includes('<')) {
    return { isEvaluation: false, scoreText: '', verdictPreview: '', fullVerdict: '' }
  }

  const hasScore = lower.includes('оценка:') || lower.includes('оценка ') || lower.includes('скор ') || lower.includes('score')
  const hasVerdict = lower.includes('вердикт:') || lower.includes('вердикт ') || lower.includes('verdict:')

  if (!hasScore && !hasVerdict) {
    return { isEvaluation: false, scoreText: '', verdictPreview: '', fullVerdict: '' }
  }

  let scoreText = ''
  if (hasScore) {
    const scoreMatch = cleanText.match(/(?:оценка|скор|score)[\s:]*([0-9]+(?:\.[0-9]+)?(?:\s*\/\s*10)?)/i)
    if (scoreMatch) {
      scoreText = scoreMatch[1].replace(/\s+/g, '')
    }
  }

  // Extract verdict / reason
  let fullVerdict = ''
  const verdictMatch = cleanText.match(/(?:вердикт|verdict)[\s:]*(.+)/i)
  if (verdictMatch) {
    fullVerdict = verdictMatch[1].trim()
  } else if (hasScore && scoreText) {
    const idx = cleanText.indexOf(scoreText)
    if (idx !== -1) {
      fullVerdict = cleanText.slice(idx + scoreText.length).replace(/^[\s\|:,.-]+/, '').trim()
    }
  }

  // Must have a real meaningful verdict of at least 4 characters to be an evaluation card
  if (!fullVerdict || fullVerdict.length < 4) {
    return { isEvaluation: false, scoreText: '', verdictPreview: '', fullVerdict: '' }
  }

  const verdictPreview = fullVerdict.replace(/\s+/g, ' ')

  return {
    isEvaluation: true,
    scoreText,
    verdictPreview,
    fullVerdict
  }
}

// Parsed vacancy header info
interface VacancyInfo {
  isVacancyHeader: boolean
  prefix?: string
  title: string
  company?: string
}

function parseVacancyHeader(cleanText: string): VacancyInfo | null {
  if (!cleanText) return null
  const trimmed = cleanText.trim()

  // Match "[3] Вакансия: ...", "#1 Вакансия: ...", "#1Вакансия: ...", or "Вакансия: ..."
  const m1 = trimmed.match(/^(?:\[([^\]]+)\]\s*|#?(\d+)\s*)?Вакансия:\s*(.+)$/i)
  if (m1) {
    let prefix = ''
    if (m1[1]) {
      const p = m1[1].trim()
      prefix = p.startsWith('#') ? p : `#${p}`
    } else if (m1[2]) {
      prefix = `#${m1[2].trim()}`
    }
    const rest = m1[3].trim()

    // Check if title has company like "Title | Компания: ..."
    const compMatch = rest.match(/^(.+?)\s*\|\s*Компания:\s*(.+)$/i)
    if (compMatch) {
      return {
        isVacancyHeader: true,
        prefix,
        title: compMatch[1].trim(),
        company: compMatch[2].trim()
      }
    }
    return {
      isVacancyHeader: true,
      prefix,
      title: rest
    }
  }

  // Match "Компания: ... | Вакансия: ..."
  const m2 = trimmed.match(/^Компания:\s*([^|]+)\s*\|\s*Вакансия:\s*(.+)$/i)
  if (m2) {
    return {
      isVacancyHeader: true,
      company: m2[1].trim(),
      title: m2[2].trim()
    }
  }

  // Match "[Стр. ... | Вакансия ...] ... "
  const m3 = trimmed.match(/^\[(Стр\.[^\]]+)\]\s*(.+)$/i)
  if (m3 && m3[1].toLowerCase().includes('ваканси')) {
    return {
      isVacancyHeader: true,
      prefix: `[${m3[1].trim()}]`,
      title: m3[2].trim()
    }
  }

  return null
}

function renderLogTextWithLinks(text: string): React.ReactNode {
  const urlRegex = /(https?:\/\/[^\s]+)/g
  if (!urlRegex.test(text)) {
    return text
  }
  const parts = text.split(urlRegex)
  return parts.map((part, idx) => {
    if (part.match(/^https?:\/\//i)) {
      return (
        <a
          key={idx}
          href={part}
          target="_blank"
          rel="noopener noreferrer"
          className="text-sky-400/90 hover:text-sky-300 underline underline-offset-2 transition-colors"
          onClick={(e) => e.stopPropagation()}
        >
          {part}
        </a>
      )
    }
    return part
  })
}

interface ActionStatusInfo {
  status: 'ok' | 'fail' | 'wait' | 'skip' | 'vision_header'
  action: string
  rest: string
}

function parseActionStatusLog(cleanText: string): ActionStatusInfo | null {
  const visionHeader = cleanText.match(/^\[VISION CHECK\]\s*(.+)$/i)
  if (visionHeader) {
    return {
      status: 'vision_header',
      action: 'VISION CHECK',
      rest: visionHeader[1].trim()
    }
  }

  const m = cleanText.match(/^\[(OK|FAIL|WAIT|SKIP)\]\s+([A-Z0-9_]+)\s*(.*)$/)
  if (!m) {
    return null
  }
  const tag = m[1].toLowerCase() as 'ok' | 'fail' | 'wait' | 'skip'
  return {
    status: tag,
    action: m[2],
    rest: m[3].trim()
  }
}

interface ProcessedLogItem {
  key: string
  log: LogEntry
  effectiveLvl: 'error' | 'warning' | 'success' | 'stage_start' | 'info'
  stageNum: number | null
  cleanText: string
  evalInfo: EvaluationInfo
  vacancyInfo: VacancyInfo | null
  actionStatusInfo?: ActionStatusInfo | null
  isLlmLog: boolean
  llmModuleName?: string
  llmModel?: string
  isThinking?: boolean
  llmDetails?: string
}

export const LiveTerminal: React.FC<LiveTerminalProps> = ({
  logs,
  stages = [],
  onClear,
  isRunning = false,
  currentStage = null,
  className = '',
  onSendInput
}) => {
  const scrollContainerRef = useRef<HTMLDivElement>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const mobileSearchInputRef = useRef<HTMLInputElement>(null)
  const toolbarRef = useRef<HTMLDivElement>(null)
  const [autoScroll, setAutoScroll] = useState(true)
  const [isUserScrolledUp, setIsUserScrolledUp] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [isMobileSearchOpen, setIsMobileSearchOpen] = useState(false)
  const [filterLevel, setFilterLevel] = useState<'all' | 'error' | 'warning' | 'success'>('all')
  const [copied, setCopied] = useState(false)
  const [statusMessage, setStatusMessage] = useState('')
  const [commandInput, setCommandInput] = useState('')
  const [history, setHistory] = useState<string[]>([])
  const [historyIndex, setHistoryIndex] = useState<number>(-1)

  // Expandable reason state for evaluation logs
  const [expandedLogKeys, setExpandedLogKeys] = useState<Record<string, boolean>>({})

  // Flag and refs to distinguish programmatic pin-to-bottom from deliberate user scroll up
  const isProgrammaticScrollRef = useRef<boolean>(false)
  const lastScrollTopRef = useRef<number>(0)
  const autoScrollEnabledRef = useRef<boolean>(true)
  const userScrolledUpRef = useRef<boolean>(false)

  // Smooth appearance streaming buffer
  const [displayedLogs, setDisplayedLogs] = useState<LogEntry[]>([])
  const pendingLogsRef = useRef<LogEntry[]>([])
  const isPacingRef = useRef<boolean>(false)
  const prevLogsLengthRef = useRef<number>(0)

  // Sync incoming logs with smooth pacing queue to avoid abrupt jumps
  useEffect(() => {
    // If cleared
    if (logs.length === 0) {
      setDisplayedLogs([])
      pendingLogsRef.current = []
      prevLogsLengthRef.current = 0
      lastScrollTopRef.current = 0
      setIsUserScrolledUp(false)
      setAutoScroll(true)
      return
    }

    // Initial load or bulk batch: display immediately without artificial delay
    if (prevLogsLengthRef.current === 0 || logs.length - prevLogsLengthRef.current > 8) {
      setDisplayedLogs(logs)
      pendingLogsRef.current = []
      prevLogsLengthRef.current = logs.length
      return
    }

    // Incremental live streaming logs arrived
    if (logs.length > prevLogsLengthRef.current) {
      const incoming = logs.slice(prevLogsLengthRef.current)
      prevLogsLengthRef.current = logs.length
      pendingLogsRef.current.push(...incoming)

      // Start smooth drain loop if not already running
      if (!isPacingRef.current) {
        isPacingRef.current = true

        const drainTick = () => {
          if (pendingLogsRef.current.length === 0) {
            isPacingRef.current = false
            return
          }

          const queueLen = pendingLogsRef.current.length
          const chunkSize = queueLen <= 2 ? 1 : queueLen <= 6 ? 2 : Math.ceil(queueLen / 3)
          const nextItems = pendingLogsRef.current.splice(0, chunkSize)

          setDisplayedLogs((prev) => [...prev, ...nextItems])

          if (pendingLogsRef.current.length > 0) {
            setTimeout(() => {
              requestAnimationFrame(drainTick)
            }, 20)
          } else {
            isPacingRef.current = false
          }
        }

        requestAnimationFrame(drainTick)
      }
    } else if (logs.length < prevLogsLengthRef.current) {
      setDisplayedLogs(logs)
      pendingLogsRef.current = []
      prevLogsLengthRef.current = logs.length
    }
  }, [logs])

  // Transform and consolidate logs:
  // 1. Removes separator lines (-------------------)
  // 2. Replaces [LLM_LIVE_START], [LLM_LIVE_END] and "Быстрая оценка..." with single module line
  // 3. Detects evaluation logs for single-line accordion
  const processedLogs = useMemo<ProcessedLogItem[]>(() => {
    const result: ProcessedLogItem[] = []

    for (let i = 0; i < displayedLogs.length; i++) {
      const log = displayedLogs[i]
      const rawText = log.text || ''

      // Skip separator lines completely
      if (isSeparatorLine(rawText)) {
        continue
      }

      // Skip redundant "Быстрая оценка соответствия..." line because LLM module line represents it
      if (
        rawText.includes('Быстрая оценка соответствия через') ||
        rawText.includes('Оценка соответствия через')
      ) {
        continue
      }

      // Skip redundant [ЛОГ] and [ЛОГ ОБНОВЛЕН] lines because verdict, score and status are already displayed in evaluation card and status line
      if (
        rawText.startsWith('[ЛОГ') ||
        rawText.includes('[ЛОГ]') ||
        rawText.includes('[ЛОГ ОБНОВЛЕН]')
      ) {
        continue
      }

      // Skip redundant "Компания: ... | Язык вакансии ... | Резюме: ..." line
      if (
        rawText.includes('Язык вакансии') ||
        (rawText.includes('Компания:') && rawText.includes('Резюме:'))
      ) {
        continue
      }

      const stageNum = resolveStageNumber(log.stage, rawText, stages)

      // Check if it's an LLM Live telemetry event
      if (rawText.includes('[LLM_LIVE_START]')) {
        const modelMatch = rawText.match(/model=([^\s]+)/)
        const model = modelMatch ? modelMatch[1] : 'qwen/qwen3.5-9b'
        const moduleName = getLlmModuleName(rawText, stageNum, log.stage)

        // Look ahead for matching [LLM_LIVE_END]
        let foundEnd: LogEntry | null = null
        for (let j = i + 1; j < displayedLogs.length; j++) {
          const nextText = displayedLogs[j]?.text || ''
          if (nextText.includes('[LLM_LIVE_END]')) {
            foundEnd = displayedLogs[j]
            break
          }
        }

        const effectiveLvl = getEffectiveLevel(log)

        if (foundEnd) {
          const endText = foundEnd.text || ''
          const elMatch = endText.match(/elapsed=([0-9\.]+)/)
          const spMatch = endText.match(/speed=([0-9\.]+)/)
          const parts: string[] = []
          if (elMatch) parts.push(`${roundNumber(parseFloat(elMatch[1]))}с`)
          if (spMatch) parts.push(`${spMatch[1]} ток/с`)
          const details = parts.length > 0 ? `(${parts.join(', ')})` : ''

          result.push({
            key: `llm-${log.timestamp}-${i}`,
            log,
            effectiveLvl,
            stageNum,
            cleanText: `${moduleName} ${model} ${details}`.trim(),
            evalInfo: { isEvaluation: false, scoreText: '', verdictPreview: '', fullVerdict: '' },
            vacancyInfo: null,
            isLlmLog: true,
            llmModuleName: moduleName,
            llmModel: model,
            isThinking: false,
            llmDetails: details
          })
        } else {
          // Model is actively thinking right now: shimmering dots
          result.push({
            key: `llm-${log.timestamp}-${i}`,
            log,
            effectiveLvl,
            stageNum,
            cleanText: `${moduleName} ${model}...`,
            evalInfo: { isEvaluation: false, scoreText: '', verdictPreview: '', fullVerdict: '' },
            vacancyInfo: null,
            isLlmLog: true,
            llmModuleName: moduleName,
            llmModel: model,
            isThinking: true,
            llmDetails: ''
          })
        }
        continue
      }

      // Skip raw [LLM_LIVE_END] because it is merged into the START entry above
      if (rawText.includes('[LLM_LIVE_END]')) {
        continue
      }

      // Skip redundant model timing line that duplicates [Модуль ...] (<time>с, <speed> ток/с)
      if (rawText.match(/Время:\s*[0-9\.]+с\s*\|\s*Скорость:\s*[0-9\.]+\s*ток\/сек/i)) {
        continue
      }

      const cleanText = cleanLogText(rawText)
      if (isSeparatorLine(cleanText)) {
        continue
      }

      // Also skip [ЛОГ] or redundant company/resume line if it passed through cleanLogText
      if (
        cleanText.startsWith('[ЛОГ') ||
        cleanText.includes('[ЛОГ]') ||
        cleanText.includes('[ЛОГ ОБНОВЛЕН]') ||
        cleanText.includes('Язык вакансии') ||
        (cleanText.includes('Компания:') && cleanText.includes('Резюме:'))
      ) {
        continue
      }

      const effectiveLvl = getEffectiveLevel(log)
      const evalInfo = parseEvaluationLog(cleanText)
      const vacancyInfo = parseVacancyHeader(cleanText)
      const actionStatusInfo = parseActionStatusLog(cleanText)

      result.push({
        key: `${log.timestamp}-${i}`,
        log,
        effectiveLvl,
        stageNum,
        cleanText,
        evalInfo,
        vacancyInfo,
        actionStatusInfo,
        isLlmLog: false
      })
    }

    return result
  }, [displayedLogs, stages])

  // Filter logs based on active filter level and search query
  const filteredLogs = useMemo(() => {
    return processedLogs.filter((item) => {
      if (filterLevel !== 'all' && item.effectiveLvl !== filterLevel) {
        return false
      }
      if (searchQuery.trim()) {
        const q = searchQuery.toLowerCase()
        return (
          item.cleanText.toLowerCase().includes(q) ||
          (item.log.timestamp && item.log.timestamp.includes(q)) ||
          item.evalInfo.fullVerdict.toLowerCase().includes(q)
        )
      }
      return true
    })
  }, [processedLogs, filterLevel, searchQuery])

  useEffect(() => {
    autoScrollEnabledRef.current = autoScroll
    userScrolledUpRef.current = isUserScrolledUp
  }, [autoScroll, isUserScrolledUp])

  // Detect deliberate user upward scroll; ignore scrollHeight growth when logs arrive in bursts
  const handleScroll = useCallback(() => {
    const el = scrollContainerRef.current
    if (!el) return
    const prevTop = lastScrollTopRef.current
    const curTop = el.scrollTop
    lastScrollTopRef.current = curTop
    if (isProgrammaticScrollRef.current) return

    const distanceFromBottom = el.scrollHeight - curTop - el.clientHeight
    // Within 80px of bottom: pinned at bottom, keep auto-scroll ON
    if (distanceFromBottom <= 80) {
      setIsUserScrolledUp(false)
      setAutoScroll(true)
    } else if (curTop < prevTop - 2 && distanceFromBottom > 120) {
      // Pause auto-scroll only when the user actively scrolled UP
      setIsUserScrolledUp(true)
    }
  }, [])

  // Snap terminal scroll cleanly to the latest log line
  const scrollToBottom = useCallback(() => {
    const el = scrollContainerRef.current
    if (!el) return
    isProgrammaticScrollRef.current = true
    el.scrollTop = el.scrollHeight
    lastScrollTopRef.current = el.scrollTop
    setIsUserScrolledUp(false)
    requestAnimationFrame(() => {
      if (scrollContainerRef.current) {
        lastScrollTopRef.current = scrollContainerRef.current.scrollTop
      }
      isProgrammaticScrollRef.current = false
    })
  }, [])

  // Pin to bottom synchronously on any log update while auto-scroll is active
  useLayoutEffect(() => {
    if (!autoScroll || isUserScrolledUp) return
    scrollToBottom()
  }, [filteredLogs, autoScroll, isUserScrolledUp, scrollToBottom])

  // Keep pinned to bottom when inner content height or container size changes (bursts, wrapping, resize)
  useEffect(() => {
    const container = scrollContainerRef.current
    const content = contentRef.current
    if (!container || typeof ResizeObserver === 'undefined') return

    const ro = new ResizeObserver(() => {
      if (autoScrollEnabledRef.current && !userScrolledUpRef.current) {
        scrollToBottom()
      }
    })
    ro.observe(container)
    if (content) ro.observe(content)
    return () => ro.disconnect()
  }, [scrollToBottom])

  // Focus input automatically when stage starts running
  useEffect(() => {
    if (isRunning && inputRef.current) {
      inputRef.current.focus()
    }
  }, [isRunning, currentStage])

  const copyLogs = async () => {
    const text = displayedLogs.map((l) => `[${l.timestamp}] ${cleanLogText(l.text)}`).join('\n')
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      setStatusMessage('Логи скопированы')
      setTimeout(() => setCopied(false), 2000)
    } catch {
      setStatusMessage('Не удалось скопировать логи')
    }
  }

  // Roving tabindex fallback for role="toolbar" when native focusgroup is unsupported
  useEffect(() => {
    const bar = toolbarRef.current
    if (!bar || 'focusGroup' in HTMLElement.prototype) return

    const getItems = () => Array.from(bar.querySelectorAll<HTMLButtonElement>('button:not([disabled])'))
    const initialItems = getItems()
    initialItems.forEach((btn, idx) => {
      btn.tabIndex = idx === 0 ? 0 : -1
    })

    const handleFocusIn = (e: FocusEvent) => {
      const target = e.target as HTMLElement | null
      if (!target) return
      const items = getItems()
      if (items.includes(target as HTMLButtonElement)) {
        items.forEach((btn) => {
          btn.tabIndex = btn === target ? 0 : -1
        })
      }
    }

    const handleKeyDownToolbar = (e: KeyboardEvent) => {
      const items = getItems()
      const currentIdx = items.indexOf(document.activeElement as HTMLButtonElement)
      if (currentIdx === -1 || items.length === 0) return

      const rtl = getComputedStyle(bar).direction === 'rtl'
      let nextIdx: number | null = null
      if (e.key === 'ArrowRight') {
        nextIdx = (currentIdx + (rtl ? -1 : 1) + items.length) % items.length
      } else if (e.key === 'ArrowLeft') {
        nextIdx = (currentIdx + (rtl ? 1 : -1) + items.length) % items.length
      } else if (e.key === 'Home') {
        nextIdx = 0
      } else if (e.key === 'End') {
        nextIdx = items.length - 1
      }

      if (nextIdx !== null) {
        e.preventDefault()
        items.forEach((btn, idx) => {
          btn.tabIndex = idx === nextIdx ? 0 : -1
        })
        items[nextIdx].focus()
      }
    }

    bar.addEventListener('focusin', handleFocusIn)
    bar.addEventListener('keydown', handleKeyDownToolbar)
    return () => {
      bar.removeEventListener('focusin', handleFocusIn)
      bar.removeEventListener('keydown', handleKeyDownToolbar)
    }
  }, [])

  const toggleExpand = (key: string) => {
    setExpandedLogKeys((prev) => ({
      ...prev,
      [key]: !prev[key]
    }))
  }

  const handleSubmit = (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    const textToSend = commandInput
    if (textToSend.trim()) {
      setHistory((prev) => [...prev, textToSend])
    }
    setHistoryIndex(-1)
    setCommandInput('')

    if (onSendInput) {
      onSendInput(textToSend)
    }

    if (autoScroll && scrollContainerRef.current) {
      setTimeout(() => {
        scrollToBottom()
      }, 40)
    }
  }

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowUp') {
      e.preventDefault()
      if (history.length === 0) return
      const nextIndex = historyIndex === -1 ? history.length - 1 : Math.max(0, historyIndex - 1)
      setHistoryIndex(nextIndex)
      setCommandInput(history[nextIndex])
    } else if (e.key === 'ArrowDown') {
      e.preventDefault()
      if (historyIndex === -1) return
      const nextIndex = historyIndex + 1
      if (nextIndex >= history.length) {
        setHistoryIndex(-1)
        setCommandInput('')
      } else {
        setHistoryIndex(nextIndex)
        setCommandInput(history[nextIndex])
      }
    }
  }

  const currentStageNumber = resolveStageNumber(currentStage, undefined, stages)

  return (
    <div className={`flex flex-col w-full max-w-full h-full min-h-0 bg-neutral-900 rounded-none font-mono text-xs overflow-hidden ${className}`}>
      {/* Live region for toolbar action announcements */}
      <p role="status" className="sr-only">
        {statusMessage}
      </p>

      {/* Header Toolbar: Single-row, container-responsive filters + right-aligned action icons */}
      <div className="logs-toolbar-container w-full flex flex-nowrap items-center gap-1.5 px-2 sm:px-2.5 py-1.5 bg-neutral-950 border-b border-neutral-800/80 text-neutral-400 shrink-0">
        {/* Desktop search input */}
        <input
          type="text"
          placeholder="Поиск в логах..."
          aria-label="Поиск в логах"
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
          className="hidden lg:block logs-search-input bg-neutral-900 border border-neutral-800 text-neutral-200 placeholder-neutral-500 px-2.5 py-1 text-xs focus:outline-none focus:border-neutral-600 font-sans rounded-none"
        />

        {/* Mobile search cube button or expanded input */}
        {isMobileSearchOpen ? (
          <div className="flex lg:hidden items-center gap-1 flex-1 min-w-0">
            <input
              ref={mobileSearchInputRef}
              type="text"
              placeholder="Поиск в логах..."
              aria-label="Поиск в логах"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  setIsMobileSearchOpen(false)
                }
              }}
              className="flex-1 min-w-0 bg-neutral-900 border border-neutral-700 text-neutral-200 placeholder-neutral-500 px-2 py-1 text-xs focus:outline-none focus:border-neutral-500 font-sans rounded-none"
            />
            <button
              type="button"
              onClick={() => {
                setSearchQuery('')
                setIsMobileSearchOpen(false)
              }}
              aria-label="Закрыть поиск"
              title="Закрыть поиск"
              className="logs-toolbar-btn p-1.5 rounded-none bg-neutral-900 border border-neutral-800 text-neutral-300 hover:text-white hover:bg-neutral-800 cursor-pointer flex items-center justify-center shrink-0"
            >
              <X className="w-3.5 h-3.5" aria-hidden="true" />
            </button>
          </div>
        ) : (
          <button
            type="button"
            onClick={() => {
              setIsMobileSearchOpen(true)
              window.setTimeout(() => mobileSearchInputRef.current?.focus(), 0)
            }}
            aria-label="Поиск в логах"
            aria-expanded={false}
            title={searchQuery ? `Поиск: ${searchQuery}` : 'Поиск в логах'}
            className={`lg:hidden logs-toolbar-btn p-1.5 rounded-none border cursor-pointer flex items-center justify-center shrink-0 ${
              searchQuery
                ? 'bg-white text-neutral-950 border-white'
                : 'bg-neutral-900 border-neutral-800 text-neutral-300 hover:text-white hover:bg-neutral-800'
            }`}
          >
            <Search className="w-3.5 h-3.5" aria-hidden="true" />
          </button>
        )}

        <div
          ref={toolbarRef}
          role="toolbar"
          aria-label="Фильтры и действия с логами"
          aria-controls="logs-output"
          {...({ focusgroup: 'toolbar wrap' } as Record<string, string>)}
          className={`flex flex-nowrap items-center justify-between gap-1.5 min-w-0 ${
            isMobileSearchOpen ? 'shrink-0 lg:flex-1' : 'flex-1'
          }`}
        >
          {/* Status Filtering */}
          <div
            role="group"
            aria-label="Фильтр по уровню"
            className={`${isMobileSearchOpen ? 'hidden lg:flex' : 'flex'} flex-nowrap items-center gap-1 shrink-0`}
          >
            <button
              type="button"
              onClick={() => setFilterLevel('all')}
              aria-pressed={filterLevel === 'all'}
              title="Показать все логи"
              className="logs-toolbar-btn logs-filter-all px-2 py-1 text-xs cursor-pointer rounded-none flex items-center justify-center shrink-0"
            >
              <span>Все</span>
            </button>

            <button
              type="button"
              data-level="error"
              onClick={() => setFilterLevel('error')}
              aria-pressed={filterLevel === 'error'}
              aria-label="Ошибки"
              title="Показать только ошибки"
              className="logs-toolbar-btn logs-filter-swatch text-xs cursor-pointer rounded-none flex items-center shrink-0"
            >
              <span className="logs-filter-label">Ошибки</span>
            </button>

            <button
              type="button"
              data-level="warning"
              onClick={() => setFilterLevel('warning')}
              aria-pressed={filterLevel === 'warning'}
              aria-label="Внимание"
              title="Показать только предупреждения"
              className="logs-toolbar-btn logs-filter-swatch text-xs cursor-pointer rounded-none flex items-center shrink-0"
            >
              <span className="logs-filter-label">Внимание</span>
            </button>

            <button
              type="button"
              data-level="success"
              onClick={() => setFilterLevel('success')}
              aria-pressed={filterLevel === 'success'}
              aria-label="Успех"
              title="Показать только успешные"
              className="logs-toolbar-btn logs-filter-swatch text-xs cursor-pointer rounded-none flex items-center shrink-0"
            >
              <span className="logs-filter-label">Успех</span>
            </button>
          </div>

          {/* Right Action Icons: Auto Scroll, Copy, Clear — always on the right in the same row */}
          <div className="flex flex-nowrap items-center gap-1 shrink-0 ml-auto">
            <span role="separator" aria-orientation="vertical" className="logs-toolbar-separator mr-0.5" />

            <div role="group" aria-label="Действия с логами" className="flex flex-nowrap items-center gap-1 shrink-0">
              <button
                type="button"
                onClick={() => {
                  const nextState = !autoScroll
                  setAutoScroll(nextState)
                  if (nextState) scrollToBottom()
                }}
                aria-pressed={autoScroll}
                aria-label="Автопрокрутка к новым логам"
                title={autoScroll ? 'Автопрокрутка к новым логам: вкл' : 'Автопрокрутка к новым логам: выкл'}
                className="logs-toolbar-btn logs-autoscroll-btn p-1.5 rounded-none cursor-pointer flex items-center justify-center"
              >
                <ArrowDownToLine className="w-3.5 h-3.5" aria-hidden="true" />
              </button>

              <button
                type="button"
                onClick={copyLogs}
                title={copied ? 'Скопировано!' : 'Копировать логи'}
                className="logs-toolbar-btn p-1.5 rounded-none bg-neutral-900 text-neutral-300 hover:text-white hover:bg-neutral-800 cursor-pointer flex items-center justify-center"
                aria-label="Копировать логи"
              >
                {copied ? (
                  <Check className="w-3.5 h-3.5 text-emerald-400" aria-hidden="true" />
                ) : (
                  <Copy className="w-3.5 h-3.5" aria-hidden="true" />
                )}
              </button>

              <button
                type="button"
                onClick={() => {
                  setDisplayedLogs([])
                  pendingLogsRef.current = []
                  onClear()
                  setStatusMessage('Логи очищены')
                }}
                title="Очистить логи"
                className="logs-toolbar-btn p-1.5 rounded-none bg-neutral-900 text-neutral-300 hover:text-white hover:bg-neutral-800 cursor-pointer flex items-center justify-center"
                aria-label="Очистить логи"
              >
                <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Terminal Output Container with instant bottom-pinning & non-jumping flow */}
      <div className="relative flex-1 min-h-0 w-full overflow-hidden">
        <div
          id="logs-output"
          ref={scrollContainerRef}
          onScroll={handleScroll}
          onClick={() => inputRef.current?.focus()}
          className="w-full h-full overflow-y-auto overflow-x-hidden p-2.5 bg-black/60 select-text overscroll-y-contain cursor-text [overflow-anchor:none]"
        >
          <div ref={contentRef} className="space-y-0.5">
          {filteredLogs.length === 0 ? (
            <div className="w-full text-neutral-600 text-center py-20 font-sans">
              {searchQuery || filterLevel !== 'all'
                ? 'Нет записей, соответствующих выбранному фильтру.'
                : 'Логи пусты. Запустите этап для отображения вывода.'}
            </div>
          ) : (
            filteredLogs.map((item) => {
              const { key, log, effectiveLvl, stageNum, cleanText, evalInfo, vacancyInfo, isLlmLog, llmModuleName, llmModel, isThinking, llmDetails } = item

              // 1. LLM Live Evaluation Log: Unified [Модуль соответствия] / [Модуль диалогов] with shimmering loading dots
              if (isLlmLog) {
                return (
                  <div
                    key={key}
                    className="w-full max-w-full min-w-0 flex items-center gap-2 px-1.5 py-0.5 leading-relaxed rounded-none font-mono text-[11.5px] text-neutral-300 animate-log-row"
                  >
                    <span className={`${getTimestampColor(effectiveLvl)} shrink-0 select-none font-mono text-[11px] tabular-nums font-normal`}>
                      {log.timestamp}
                    </span>

                    {stageNum !== null && (
                      <span className="text-neutral-400 shrink-0 select-none font-mono font-medium text-[11px]">
                        [{stageNum}]
                      </span>
                    )}

                    <span className="text-neutral-400 font-mono text-[11px] font-medium shrink-0">
                      {llmModuleName || '[Нейросеть]'}
                    </span>

                    <span className="font-semibold text-neutral-200 font-mono text-[11.5px]">
                      {llmModel}
                    </span>

                    {isThinking ? (
                      <span className="inline-flex items-center gap-1.5 ml-2 select-none" title="Нейросеть обрабатывает запрос...">
                        <span className="shimmer-dot shimmer-dot-1 w-1.5 h-1.5 rounded-full bg-neutral-100"></span>
                        <span className="shimmer-dot shimmer-dot-2 w-1.5 h-1.5 rounded-full bg-neutral-100"></span>
                        <span className="shimmer-dot shimmer-dot-3 w-1.5 h-1.5 rounded-full bg-neutral-100"></span>
                      </span>
                    ) : (
                      <span className="text-neutral-400 text-[11px] font-mono ml-1">
                        {llmDetails}
                      </span>
                    )}
                  </div>
                )
              }

              // 2. Vacancy Header Line: Clean single line without backgrounds or borders, ellipsis if too long
              if (vacancyInfo && vacancyInfo.isVacancyHeader) {
                return (
                  <div
                    key={key}
                    className="w-full max-w-full min-w-0 flex items-center gap-2 px-1.5 py-0.5 mt-2.5 leading-relaxed rounded-none font-mono text-[11.5px] select-text animate-log-row text-neutral-300"
                  >
                    <span className={`${getTimestampColor(effectiveLvl)} shrink-0 select-none font-mono text-[11px] tabular-nums font-normal`}>
                      {log.timestamp}
                    </span>

                    {stageNum !== null && (
                      <span className="text-neutral-400 shrink-0 select-none font-mono font-medium text-[11px]">
                        [{stageNum}]
                      </span>
                    )}

                    <div className="flex-1 min-w-0 overflow-hidden text-ellipsis whitespace-nowrap">
                      {vacancyInfo.prefix && (
                        <span className="text-neutral-400 font-mono font-medium text-[11px] mr-1.5 shrink-0">
                          {vacancyInfo.prefix}
                        </span>
                      )}
                      <span className="text-neutral-400 font-mono text-[11px] mr-1.5 shrink-0">
                        Вакансия:
                      </span>
                      <span className="text-white font-semibold tracking-tight">
                        {vacancyInfo.title}
                      </span>
                      {vacancyInfo.company && (
                        <span className="text-neutral-400 text-xs ml-1.5">
                          ({vacancyInfo.company})
                        </span>
                      )}
                    </div>
                  </div>
                )
              }

              // 3. Evaluation / Verdict Log: Strictly ONE line when collapsed, unfolds on click, clean blue dots without backgrounds/borders
              if (evalInfo.isEvaluation) {
                const isExpanded = !!expandedLogKeys[key]

                return (
                  <div
                    key={key}
                    onClick={() => toggleExpand(key)}
                    className="w-full max-w-full min-w-0 flex items-start gap-2 px-1.5 py-0.5 leading-relaxed rounded-none font-mono text-[11.5px] cursor-pointer transition-colors text-neutral-300 animate-log-row"
                    title={isExpanded ? 'Нажмите, чтобы свернуть в одну строку' : 'Нажмите, чтобы развернуть полный вердикт'}
                  >
                    <span className={`${getTimestampColor(effectiveLvl)} shrink-0 select-none font-mono text-[11px] tabular-nums font-normal pt-[1px]`}>
                      {log.timestamp}
                    </span>

                    {stageNum !== null && (
                      <span className="text-neutral-400 shrink-0 select-none font-mono font-medium text-[11px] pt-[1px]">
                        [{stageNum}]
                      </span>
                    )}

                    <div className={`flex-1 min-w-0 ${isExpanded ? 'whitespace-normal break-words select-text' : 'flex items-center gap-1.5 overflow-hidden text-ellipsis whitespace-nowrap'}`}>
                      {evalInfo.scoreText && (
                        <>
                          <span className="text-neutral-400 shrink-0">Оценка:</span>
                          <span className="font-bold text-neutral-100 shrink-0 mr-1.5">
                            {evalInfo.scoreText}
                          </span>
                          {evalInfo.fullVerdict && (
                            <span className="text-neutral-500 shrink-0 mr-1.5">|</span>
                          )}
                        </>
                      )}

                      {evalInfo.fullVerdict && (
                        <>
                          <span className="text-neutral-400 shrink-0 mr-1.5">Вердикт:</span>
                          <span className={isExpanded ? 'text-neutral-200 select-text leading-relaxed' : 'truncate text-neutral-300 min-w-0'}>
                            {isExpanded ? evalInfo.fullVerdict : evalInfo.verdictPreview}
                          </span>
                        </>
                      )}

                      {/* Clean Blue Expander Dots - No boxes, no borders, no backgrounds */}
                      <span
                        className="text-sky-400 hover:text-sky-300 font-bold ml-1 cursor-pointer shrink-0 select-none tracking-widest text-xs"
                        title={isExpanded ? 'Свернуть в одну строку' : 'Развернуть полный вердикт'}
                      >
                        {isExpanded ? '▲' : '...'}
                      </span>
                    </div>
                  </div>
                )
              }

              // 3.5 Action & Vision Status Lines (clean colored dot + uppercase action + concise rest)
              if (item.actionStatusInfo) {
                const { status, action, rest } = item.actionStatusInfo
                const dotColor =
                  status === 'ok'
                    ? 'bg-[#6bb587]'
                    : status === 'fail'
                    ? 'bg-[#cf6671]'
                    : status === 'wait' || status === 'vision_header'
                    ? 'bg-[#7ea2d6]'
                    : 'bg-neutral-500'
                const textColor =
                  status === 'ok'
                    ? 'text-[#96d8af]'
                    : status === 'fail'
                    ? 'text-[#f5a3ab]'
                    : status === 'wait'
                    ? 'text-[#a8c3ea]'
                    : status === 'vision_header'
                    ? 'text-neutral-200 font-semibold'
                    : 'text-neutral-400'
                const tsColor =
                  status === 'ok'
                    ? 'text-[#6bb587]'
                    : status === 'fail'
                    ? 'text-[#cf6671]'
                    : status === 'wait' || status === 'vision_header'
                    ? 'text-[#7ea2d6]'
                    : 'text-neutral-500'

                return (
                  <div
                    key={key}
                    className={`w-full max-w-full min-w-0 flex items-start gap-2 px-1.5 py-0.5 leading-relaxed font-mono text-[11.5px] ${
                      status === 'vision_header' ? 'mt-1 text-neutral-200' : 'pl-3'
                    } animate-log-row`}
                  >
                    <span className={`${tsColor} shrink-0 select-none font-mono text-[11px] tabular-nums font-normal`}>
                      {log.timestamp}
                    </span>

                    {stageNum !== null && (
                      <span className="text-neutral-400 shrink-0 select-none font-mono font-medium text-[11px]">
                        [{stageNum}]
                      </span>
                    )}

                    <span className={`w-2 h-2 rounded-full shrink-0 mt-[5px] ${dotColor}`} aria-hidden="true" />

                    <span className="flex-1 min-w-0 whitespace-pre-wrap break-words [overflow-wrap:anywhere] select-text">
                      <span className={`font-semibold tracking-wide mr-1.5 ${status === 'vision_header' ? 'text-[#7ea2d6]' : textColor}`}>
                        {action}
                      </span>
                      {rest && (
                        <span className={status === 'vision_header' ? 'text-neutral-300 font-normal' : textColor}>
                          {rest}
                        </span>
                      )}
                    </span>
                  </div>
                )
              }

              // 4. Standard Clean Log Line (Emoji-free, stage digit only, no divider lines)
              return (
                <div
                  key={key}
                  className={`w-full max-w-full min-w-0 flex items-start gap-2 px-1.5 py-0.5 leading-relaxed rounded-none font-mono text-[11.5px] transition-colors ${getLogClass(
                    effectiveLvl,
                    log.text
                  )} animate-log-row`}
                >
                  <span className={`${getTimestampColor(effectiveLvl)} shrink-0 select-none font-mono text-[11px] tabular-nums font-normal`}>
                    {log.timestamp}
                  </span>

                  {stageNum !== null && (
                    <span className="text-neutral-400 shrink-0 select-none font-mono font-medium text-[11px]">
                      [{stageNum}]
                    </span>
                  )}

                  <span className="flex-1 min-w-0 w-full whitespace-pre-wrap break-words break-all [overflow-wrap:anywhere] select-text">
                    {renderLogTextWithLinks(cleanText)}
                  </span>
                </div>
              )
            })
          )}
          </div>
        </div>

        {/* Floating pill when user scrolled up: only appears if user scrolled far up */}
        {isUserScrolledUp && (
          <div className="absolute bottom-2.5 right-3 z-10">
            <button
              type="button"
              onClick={() => {
                setAutoScroll(true)
                scrollToBottom()
                inputRef.current?.focus()
              }}
              className="flex items-center gap-1.5 px-2.5 py-1 bg-neutral-850 hover:bg-neutral-800 text-neutral-200 text-xs shadow-lg transition-all cursor-pointer font-sans"
              title="Перейти к свежим логам"
            >
              <ArrowDown className="w-3.5 h-3.5 text-neutral-300" />
              <span>К новым логам</span>
            </button>
          </div>
        )}
      </div>

      {/* Terminal Command Input Prompt (Interactive Stdin / Command Prompt) */}
      <form
        onSubmit={handleSubmit}
        className="w-full flex items-center gap-2 px-3 py-1.5 bg-neutral-950 border-t border-neutral-800 shrink-0 select-none"
      >
        {currentStageNumber !== null ? (
          <div className="flex items-center shrink-0 font-mono text-xs text-neutral-300 font-medium">
            <span>[{currentStageNumber}]</span>
          </div>
        ) : currentStage ? (
          <div className="flex items-center shrink-0 font-mono text-xs text-neutral-400 font-medium">
            <span>[{currentStage}]</span>
          </div>
        ) : null}

        <input
          ref={inputRef}
          type="text"
          value={commandInput}
          onChange={(e) => {
            setCommandInput(e.target.value)
            setHistoryIndex(-1)
          }}
          onKeyDown={handleKeyDown}
          placeholder={
            isRunning
              ? 'Введите ответ, команду или текст капчи (два слова) и нажмите [Enter]...'
              : 'Терминал готов к вводу данных (Enter для отправки)...'
          }
          className="flex-1 min-w-0 bg-neutral-900 border border-neutral-800 text-neutral-100 placeholder-neutral-500 px-2.5 py-1.5 text-xs font-mono rounded-none focus:outline-none focus:border-neutral-600 transition-colors"
        />

        <button
          type="submit"
          title="Отправить команду / подтверждение в терминал [Enter]"
          className="px-2.5 py-1.5 bg-neutral-800 hover:bg-neutral-700 active:bg-neutral-600 text-neutral-200 hover:text-white rounded-none text-xs font-mono transition-colors cursor-pointer shrink-0 flex items-center gap-1.5 font-medium"
        >
          <CornerDownLeft className="w-3.5 h-3.5 text-white" />
          <span className="hidden sm:inline">Ввод</span>
        </button>
      </form>
    </div>
  )
}

function roundNumber(num: number, decimals: number = 1): number {
  if (isNaN(num)) return 0
  const factor = Math.pow(10, decimals)
  return Math.round(num * factor) / factor
}
