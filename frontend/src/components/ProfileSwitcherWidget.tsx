import React, { useState, useEffect, useRef, useCallback } from 'react'
import { User, Check, RotateCcw } from 'lucide-react'
import { apiFetch } from '@/lib/api'

export interface ProfileItem {
  id: string
  name: string
  description: string
  is_active: boolean
  has_ru_resume: boolean
  has_en_resume: boolean
  has_llm: boolean
  qa_count: number
}

interface ProfilesResponse {
  active_profile: string
  profiles: ProfileItem[]
}

interface ProfileSwitcherWidgetProps {
  isRunning: boolean
  refreshTrigger?: number
  onProfileSwitched: (activeProfile: string, needsOnboarding: boolean) => void
}

export const ProfileSwitcherWidget: React.FC<ProfileSwitcherWidgetProps> = ({
  isRunning,
  refreshTrigger = 0,
  onProfileSwitched
}) => {
  const [isOpen, setIsOpen] = useState(false)
  const [data, setData] = useState<ProfilesResponse | null>(null)
  const [isBusy, setIsBusy] = useState(false)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const containerRef = useRef<HTMLDivElement>(null)

  const fetchProfiles = useCallback(async () => {
    try {
      const res = await apiFetch('/api/profiles')
      if (res.ok) {
        const json: ProfilesResponse = await res.json()
        setData(json)
      }
    } catch {
      // ignore
    }
  }, [])

  useEffect(() => {
    fetchProfiles()
  }, [fetchProfiles, refreshTrigger])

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
      fetchProfiles()
      document.addEventListener('mousedown', handleOutsideClick)
      document.addEventListener('keydown', handleKeyDown)
    }
    return () => {
      document.removeEventListener('mousedown', handleOutsideClick)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [isOpen, fetchProfiles])

  const handleSwitch = async (profileId: string) => {
    if (isBusy || isRunning) return
    setIsBusy(true)
    setErrorMsg(null)
    try {
      const res = await apiFetch('/api/profiles/switch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile_id: profileId })
      })
      const json = await res.json().catch(() => ({}))
      if (!res.ok) {
        setErrorMsg(json.detail || 'Не удалось переключить профиль')
        return
      }
      if (json.profiles_state) setData(json.profiles_state)
      setIsOpen(false)
      onProfileSwitched(profileId, Boolean(json.onboarding?.needs_onboarding))
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err))
    } finally {
      setIsBusy(false)
    }
  }

  const handleResetSandbox = async (e: React.MouseEvent) => {
    e.stopPropagation()
    if (isBusy || isRunning) return
    setIsBusy(true)
    setErrorMsg(null)
    try {
      const res = await apiFetch('/api/profiles/reset_sandbox', { method: 'POST' })
      const json = await res.json().catch(() => ({}))
      if (!res.ok) {
        setErrorMsg(json.detail || 'Не удалось сбросить Профиль 2')
        return
      }
      if (json.profiles_state) setData(json.profiles_state)
      if (data?.active_profile === 'profile_2') {
        setIsOpen(false)
        onProfileSwitched('profile_2', true)
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err))
    } finally {
      setIsBusy(false)
    }
  }

  const activeId = data?.active_profile || 'profile_1'
  const isSandbox = activeId === 'profile_2'

  return (
    <div className={`relative shrink-0 ${isOpen ? 'z-50' : ''}`} ref={containerRef}>
      <button
        type="button"
        onClick={() => setIsOpen((v) => !v)}
        disabled={isRunning}
        title="Переключение профиля (Профиль 1 — основной, Профиль 2 — холодный старт)"
        className={`h-[30px] px-2 sm:px-2.5 flex items-center gap-1 sm:gap-1.5 text-[11px] sm:text-xs font-mono font-bold rounded-none border transition-colors cursor-pointer select-none whitespace-nowrap disabled:opacity-50 ${
          isOpen
            ? 'bg-white text-neutral-950 border-white'
            : isSandbox
              ? 'bg-amber-950/80 hover:bg-amber-900/80 text-amber-200 border-amber-700/80'
              : 'bg-neutral-900 hover:bg-neutral-800 text-neutral-200 border-neutral-800 hover:border-neutral-700'
        }`}
      >
        <User className="w-3.5 h-3.5 shrink-0" />
        <span>{isSandbox ? 'Профиль 2' : 'Профиль 1'}</span>
      </button>

      <div
        className={`absolute top-full right-0 w-[290px] max-w-[calc(100vw-1.25rem)] mt-0 bg-white text-neutral-950 p-3 pt-2.5 z-50 text-xs font-mono rounded-none shadow-2xl border border-neutral-200 transition-[opacity,transform] duration-150 ease-out ${
          isOpen
            ? 'opacity-100 translate-y-0 pointer-events-auto'
            : 'opacity-0 -translate-y-1 pointer-events-none'
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="pb-2 border-b border-neutral-100 text-[11px] font-bold uppercase tracking-wider text-neutral-500">
          Выбор профиля данных
        </div>

        <div className="py-2 space-y-1.5">
          {(data?.profiles || []).map((p) => (
            <button
              key={p.id}
              type="button"
              disabled={isBusy}
              onClick={() => handleSwitch(p.id)}
              className={`w-full p-2 border text-left transition-colors cursor-pointer disabled:opacity-50 ${
                p.is_active
                  ? 'bg-neutral-900 text-white border-neutral-900'
                  : 'bg-neutral-50 hover:bg-neutral-100 text-neutral-950 border-neutral-200'
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-bold">{p.name}</span>
                {p.is_active && <Check className="w-3.5 h-3.5 text-emerald-400 shrink-0" />}
              </div>
              <div className={`text-[10px] mt-0.5 ${p.is_active ? 'text-neutral-300' : 'text-neutral-500'}`}>
                {p.description}
              </div>
              <div className={`text-[10px] mt-1 ${p.is_active ? 'text-neutral-400' : 'text-neutral-500'}`}>
                Резюме: {Number(p.has_ru_resume) + Number(p.has_en_resume)}/2 · Q&A: {p.qa_count}
              </div>
            </button>
          ))}
        </div>

        {errorMsg && (
          <div className="text-[10px] text-red-700 bg-red-50 border border-red-200 px-2 py-1 mb-2">
            {errorMsg}
          </div>
        )}

        <div className="pt-2 border-t border-neutral-100">
          <button
            type="button"
            disabled={isBusy || isRunning}
            onClick={handleResetSandbox}
            className="w-full h-7 flex items-center justify-center gap-1.5 bg-neutral-100 hover:bg-neutral-200 text-neutral-800 text-[11px] font-semibold rounded-none cursor-pointer disabled:opacity-50"
            title="Очистить тестовый Профиль 2 (Профиль 1 не затрагивается)"
          >
            <RotateCcw className="w-3 h-3" />
            <span>Сбросить Профиль 2 (холодный старт)</span>
          </button>
        </div>
      </div>
    </div>
  )
}
