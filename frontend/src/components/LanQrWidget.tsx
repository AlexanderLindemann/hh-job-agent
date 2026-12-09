import React, { useState, useEffect, useRef, useCallback } from 'react'
import { QrCode, X, Copy, Check, RefreshCw } from 'lucide-react'
import QRCode from 'qrcode'
import { apiFetch } from '@/lib/api'

interface LanAccessPayload {
  ip: string
  port: number
  base_url: string
  url: string
  is_lan_available: boolean
}

async function copyTextSafely(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // Fallback below for HTTP LAN origins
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

export const LanQrWidget: React.FC = () => {
  const [isOpen, setIsOpen] = useState(false)
  const [data, setData] = useState<LanAccessPayload | null>(null)
  const [qrDataUrl, setQrDataUrl] = useState<string>('')
  const [isLoading, setIsLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const dialogRef = useRef<HTMLDialogElement>(null)

  const loadLanAccess = useCallback(async () => {
    setIsLoading(true)
    setError(null)
    try {
      const res = await apiFetch('/api/lan_access')
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`)
      }
      const payload: LanAccessPayload = await res.json()
      setData(payload)
      const qr = await QRCode.toDataURL(payload.url, {
        width: 224,
        margin: 2,
        errorCorrectionLevel: 'M',
        color: {
          dark: '#09090b',
          light: '#ffffff'
        }
      })
      setQrDataUrl(qr)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось получить адрес сети')
    } finally {
      setIsLoading(false)
    }
  }, [])

  useEffect(() => {
    const dlg = dialogRef.current
    if (!dlg) return
    if (isOpen) {
      loadLanAccess()
      if (!dlg.open) dlg.showModal()
    } else {
      setCopied(false)
      if (dlg.open) dlg.close()
    }
  }, [isOpen, loadLanAccess])

  const handleCopyLink = async () => {
    if (!data?.url) return
    const ok = await copyTextSafely(data.url)
    if (ok) {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    }
  }

  return (
    <>
      <button
        type="button"
        onClick={() => setIsOpen(true)}
        title="Открыть на телефоне по Wi-Fi (QR-код)"
        aria-label="Открыть на телефоне по Wi-Fi (QR-код)"
        className="w-[30px] h-[30px] flex items-center justify-center rounded-none border bg-neutral-900 hover:bg-neutral-800 text-neutral-300 hover:text-white border-neutral-800 hover:border-neutral-700 transition-colors cursor-pointer select-none shrink-0"
      >
        <QrCode className="w-3.5 h-3.5" />
      </button>

      <dialog
        ref={dialogRef}
        {...({ closedby: 'any' } as Record<string, string>)}
        aria-labelledby="lan-qr-dialog-title"
        onClose={() => setIsOpen(false)}
        onClick={(e) => {
          if (e.target === dialogRef.current) {
            setIsOpen(false)
          }
        }}
        className="p-0 bg-[#0c0c0f] text-neutral-100 rounded-2xl border border-white/25 shadow-[0_24px_64px_rgba(0,0,0,0.85)] max-w-xs w-[90vw] m-auto font-sans outline-none overflow-hidden"
      >
        <div className="flex items-center justify-between px-4 py-3 border-b border-white/10">
          <h2 id="lan-qr-dialog-title" className="text-sm font-semibold text-white">
            Открыть на телефоне
          </h2>
          <button
            type="button"
            onClick={() => setIsOpen(false)}
            aria-label="Закрыть"
            className="p-1 rounded-lg text-neutral-400 hover:text-white hover:bg-white/[0.08] transition-colors cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-5 flex flex-col items-center text-center gap-3.5">
          {error ? (
            <div className="py-6 space-y-3">
              <p className="text-xs text-red-300">{error}</p>
              <button
                type="button"
                onClick={loadLanAccess}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-white/[0.08] hover:bg-white/[0.14] text-xs text-white transition-colors cursor-pointer"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                <span>Повторить</span>
              </button>
            </div>
          ) : (
            <>
              <div className="bg-white p-2 rounded-xl shadow-inner">
                {isLoading || !qrDataUrl ? (
                  <div className="w-52 h-52 flex items-center justify-center text-neutral-400 text-xs">
                    Загрузка...
                  </div>
                ) : (
                  <img
                    src={qrDataUrl}
                    alt="QR-код для открытия на телефоне"
                    className="w-52 h-52 block select-none"
                  />
                )}
              </div>

              {data && (
                <div className="w-full space-y-2">
                  <div className="text-xs font-mono text-neutral-300 truncate">
                    {data.base_url}
                  </div>
                  {!data.is_lan_available && (
                    <p className="text-[11px] text-amber-300/90">
                      Локальный Wi-Fi IP не найден. Проверьте подключение компьютера к сети.
                    </p>
                  )}
                  <button
                    type="button"
                    onClick={handleCopyLink}
                    className="w-full h-8 flex items-center justify-center gap-1.5 rounded-lg bg-white/[0.07] hover:bg-white/[0.12] text-xs font-medium text-neutral-200 hover:text-white transition-colors cursor-pointer"
                  >
                    {copied ? (
                      <>
                        <Check className="w-3.5 h-3.5 text-emerald-400" />
                        <span>Ссылка скопирована</span>
                      </>
                    ) : (
                      <>
                        <Copy className="w-3.5 h-3.5" />
                        <span>Копировать ссылку</span>
                      </>
                    )}
                  </button>
                </div>
              )}

              <p className="text-[11px] text-neutral-400 leading-relaxed">
                Подключите телефон к той же сети Wi-Fi и наведите камеру.
              </p>
            </>
          )}
        </div>
      </dialog>
    </>
  )
}
