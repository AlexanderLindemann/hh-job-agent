import React, { useState, useEffect, useRef, useCallback } from 'react'
import { QrCode } from 'lucide-react'
import QRCode from 'qrcode'
import { apiFetch } from '@/lib/api'

interface LanAccessPayload {
  ip: string
  port: number
  base_url: string
  url: string
  is_lan_available: boolean
}

export const LanQrWidget: React.FC = () => {
  const [isOpen, setIsOpen] = useState(false)
  const [qrDataUrl, setQrDataUrl] = useState<string>('')
  const [isLoading, setIsLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)

  const loadLanAccess = useCallback(async () => {
    setIsLoading(true)
    setError(null)
    try {
      const res = await apiFetch('/api/lan_access')
      const contentType = res.headers.get('content-type') || ''
      if (!res.ok) {
        if (res.status === 404) {
          throw new Error('Локальный сервер запущен в старой версии. Перезапустите Studio/мост.')
        }
        throw new Error(`HTTP ${res.status}`)
      }
      if (!contentType.includes('application/json')) {
        throw new Error('Локальный сервер вернул HTML вместо JSON — перезапустите Studio/мост.')
      }
      const payload: LanAccessPayload = await res.json()
      const qr = await QRCode.toDataURL(payload.url, {
        width: 240,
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
      if (dlg.open) dlg.close()
    }
  }, [isOpen, loadLanAccess])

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
        aria-label="QR-код для открытия на телефоне"
        onClose={() => setIsOpen(false)}
        onClick={(e) => {
          if (e.target === dialogRef.current) {
            setIsOpen(false)
          }
        }}
        className="p-0 bg-[#0c0c0f] text-neutral-100 rounded-2xl border border-white/25 shadow-[0_24px_64px_rgba(0,0,0,0.85)] m-auto outline-none overflow-hidden"
      >
        {error ? (
          <div className="text-red-300 text-xs p-6 max-w-xs text-center">
            {error}
          </div>
        ) : (
          <div className="p-6">
            <div className="bg-white p-3 rounded-xl">
              {isLoading || !qrDataUrl ? (
                <div className="w-56 h-56 flex items-center justify-center text-neutral-400 text-xs">
                  ...
                </div>
              ) : (
                <img
                  src={qrDataUrl}
                  alt="QR-код для открытия на телефоне"
                  className="w-56 h-56 block select-none"
                />
              )}
            </div>
          </div>
        )}
      </dialog>
    </>
  )
}
